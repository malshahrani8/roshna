import os
import time
import random
import string
from functools import wraps
from collections import defaultdict
from datetime import datetime

from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, send_from_directory
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
from dotenv import load_dotenv
import cloudinary
import cloudinary.uploader

load_dotenv()

app = Flask(__name__)
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'dev-key-change-me')

# --- Neon / PostgreSQL connection (SSL إلزامي) ---
# ⚠️ الإصلاح: إجبار SQLAlchemy على استخدام psycopg2 بدلاً من psycopg (v3)
raw_uri = os.getenv('DATABASE_URL', '')
if raw_uri.startswith('postgres://'):
    raw_uri = 'postgresql+psycopg2://' + raw_uri[len('postgres://'):]
elif raw_uri.startswith('postgresql://'):
    raw_uri = 'postgresql+psycopg2://' + raw_uri[len('postgresql://'):]

app.config['SQLALCHEMY_DATABASE_URI'] = raw_uri
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['MAX_CONTENT_LENGTH'] = 5 * 1024 * 1024  # 5MB

# --- كوكيز آمنة خلف HTTPS (Render) ---
if os.getenv('FLASK_ENV') == 'production':
    app.config['SESSION_COOKIE_SECURE'] = True
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

db = SQLAlchemy(app)
cloudinary.config(cloudinary_url=os.getenv('CLOUDINARY_URL'))
IBAN = os.getenv('IBAN', 'SA0000000000000000000000')
COMMISSION_RATE = 0.01

# --- حدّ معدّل بسيط لكل IP ---
_rate_store = defaultdict(list)
def rate_limit(limit=5, window=60):
    def deco(f):
        @wraps(f)
        def wrapper(*a, **k):
            ip = request.headers.get('X-Forwarded-For', request.remote_addr)
            now = time.time()
            hits = [t for t in _rate_store[ip] if now - t < window]
            if len(hits) >= limit:
                return jsonify({"error": {"code": "rate_limited", "message": "محاولات كثيرة، انتظر قليلاً"}}), 429
            hits.append(now)
            _rate_store[ip] = hits
            return f(*a, **k)
        return wrapper
    return deco

# ---------------- Models ----------------
class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    phone = db.Column(db.String(20), nullable=False, unique=True)
    password_hash = db.Column(db.String(200), nullable=False)
    is_phone_hidden = db.Column(db.Boolean, default=True)
    is_trusted = db.Column(db.Boolean, default=False)
    role = db.Column(db.String(20), default='user')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    ads = db.relationship('Ad', backref='seller', lazy=True)
    transactions = db.relationship('Transaction', backref='seller', lazy=True)
    reviews_given = db.relationship('Review', foreign_keys='Review.reviewer_id', backref='reviewer', lazy=True)
    reviews_received = db.relationship('Review', foreign_keys='Review.seller_id', backref='seller_reviewed', lazy=True)

class Category(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name_ar = db.Column(db.String(100), nullable=False)
    name_en = db.Column(db.String(100), nullable=False)
    subcategories = db.Column(db.String(500))

class Location(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    city = db.Column(db.String(50), default='بيشة')
    name_ar = db.Column(db.String(100), nullable=False)

class Ad(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=False)
    price = db.Column(db.Float, nullable=False)
    ad_type = db.Column(db.String(20), default='sale')
    category_id = db.Column(db.Integer, db.ForeignKey('category.id'), nullable=False)
    location_id = db.Column(db.Integer, db.ForeignKey('location.id'), nullable=False)
    has_delivery = db.Column(db.Boolean, default=False)
    images = db.Column(db.String(500))
    status = db.Column(db.String(20), default='active')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    seller_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    category = db.relationship('Category')
    location = db.relationship('Location')
    reviews = db.relationship('Review', backref='ad', lazy=True)

class Transaction(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    ad_id = db.Column(db.Integer, db.ForeignKey('ad.id'), nullable=False)
    seller_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    final_price = db.Column(db.Float, nullable=False)
    commission_amount = db.Column(db.Float, nullable=False)
    ref_number = db.Column(db.String(20), unique=True, nullable=False)
    receipt_url = db.Column(db.String(500))
    status = db.Column(db.String(20), default='pending')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class Review(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    reviewer_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    seller_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    ad_id = db.Column(db.Integer, db.ForeignKey('ad.id'), nullable=False)
    rating = db.Column(db.Integer, nullable=False)  # 1-5
    comment = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class SiteSettings(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(100), unique=True, nullable=False)
    value = db.Column(db.Text, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

# ---------------- Helpers ----------------
def generate_ref():
    return "RSH-" + ''.join(random.choices(string.digits, k=4))

def get_setting(key, default=''):
    s = SiteSettings.query.filter_by(key=key).first()
    return s.value if s else default

def seed_data():
    if Category.query.count() == 0:
        cats = [
            ("الإلكترونيات والوسائط", "Electronics & Media", "هواتف, لابتوب, تلفزيونات, كاميرات, ألعاب, ساعات"),
            ("المنزل والحديقة", "Home & Garden", "أثاث, أجهزة منزلية, ديكور, مطبخ, حدائق, أدوات"),
            ("المركبات", "Vehicles", "سيارات, شاحنات, دراجات نارية, قوارب, قطع غيار"),
            ("الملابس والأحذية", "Clothing, Shoes & Accessories", "رجالي, نسائي, أحذية, حقائب, مجوهرات"),
            ("مستلزمات الأطفال", "Baby & Kids", "عربات, أثاث غرف, ملابس, رضاعة"),
            ("الألعاب والهوايات", "Toys, Games & Hobbies", "ألعاب أطفال, طاولة, آلات موسيقية, كتب, فنون"),
            ("الرياضة والأنشطة الخارجية", "Sports & Outdoors", "دراجات هوائية, لياقة, تخييم, رياضات مائية"),
            ("المقتنيات والفنون", "Collectibles & Art", "تحف, مقتنيات نادرة, لوحات"),
            ("مستلزمات الحيوانات الأليفة", "Pet Supplies", "كلاب, قطط, أقفاص, أحواض"),
            ("الصحة والجمال", "Health & Beauty", "عطور, تجميل, عناية, معدات طبية"),
            ("مستلزمات الزفاف", "Wedding", "فساتين, ديكورات حفلات"),
            ("معدات الأعمال", "Business Equipment", "أثاث مكاتب, معدات مطاعم, معدات صناعية"),
            ("التذاكر", "Tickets", "فعاليات, حفلات, مباريات"),
            ("الزراعة والتمور وعام", "Agriculture, Dates & General", "تمور, مستلزمات مزارع, مواشي, سلع متنوعة"),
        ]
        for ar, en, sub in cats:
            db.session.add(Category(name_ar=ar, name_en=en, subcategories=sub))
        for loc in ["وسط البلد","المطار","الخالدية","النزهة","الحزام","نمران","تبالة","النقيع","صمخ","الحازمي","الثنية"]:
            db.session.add(Location(name_ar=loc))
        
        # محتوى افتراضي للشروط والأحكام
        default_terms = """<h2>الشروط والأحكام وسياسة الخصوصية</h2>
<p>مرحباً بك في منصة <strong>روشنـا (Roshna)</strong>، وهي منصة إلكترونية محلية للبيع والشراء تنطلق في محافظة بيشة بالمملكة العربية السعودية.</p>
<h3>1. دور المنصة</h3>
<p>روشنـا هي وسيط تقني فقط يربط بين البائعين والمشترين، وليست طرفاً في أي صفقة بيع أو شراء.</p>
<h3>2. نظام العمولة (1%)</h3>
<p>عند إتمام بيع سلعة عبر المنصة، يلتزم البائع بسداد عمولة مقدارها 1% من قيمة البيع النهائية.</p>
<h3>3. حماية البيانات</h3>
<p>تلتزم روشنـا بحماية بياناتك الشخصية وفق نظام حماية البيانات الشخصية السعودي (PDPL).</p>
<p>للتواصل: <a href="mailto:support@roshna.sa">support@roshna.sa</a></p>"""
        db.session.add(SiteSettings(key='terms_and_conditions', value=default_terms))
        db.session.add(SiteSettings(key='privacy_policy', value='<h2>سياسة الخصوصية</h2><p>نلتزم بحماية بياناتك الشخصية...</p>'))
        
        db.session.add(User(name="مدير النظام", phone="0500000000",
                            password_hash=generate_password_hash("admin123"),
                            role="admin", is_trusted=True))
        db.session.commit()

def init_db():
    with app.app_context():
        db.create_all()
        seed_data()

# ---------------- Routes ----------------
@app.route('/health')
def health():
    return jsonify({"status": "healthy", "db": bool(raw_uri), "time": datetime.utcnow().isoformat()}), 200

@app.route('/service-worker.js')
def sw():
    return send_from_directory('static', 'sw.js', mimetype='application/javascript')

@app.route('/')
def index():
    lang = session.get('lang', 'ar')
    ads = Ad.query.filter_by(status='active').order_by(Ad.created_at.desc()).limit(20).all()
    categories = Category.query.all()
    return render_template('index.html', ads=ads, categories=categories, lang=lang)

@app.route('/auth', methods=['GET', 'POST'])
@rate_limit(limit=6, window=60)
def auth():
    if request.method == 'POST':
        action = request.form.get('action')
        phone = request.form.get('phone', '').strip()
        password = request.form.get('password', '')
        if not phone or not password:
            flash("أدخل رقم الجوال وكلمة المرور.", "error"); return redirect(url_for('auth'))

        if action == 'register':
            name = request.form.get('name', '').strip()
            if not name:
                flash("الاسم مطلوب.", "error"); return redirect(url_for('auth'))
            if not request.form.get('agree_commission') or not request.form.get('agree_terms'):
                flash("يجب الموافقة على إقرار العمولة والشروط والأحكام.", "error"); return redirect(url_for('auth'))
            if User.query.filter_by(phone=phone).first():
                flash("رقم الجوال مسجّل مسبقاً — سجّل الدخول.", "error"); return redirect(url_for('auth'))
            u = User(name=name, phone=phone, password_hash=generate_password_hash(password), is_phone_hidden=True)
            db.session.add(u); db.session.commit()
            session['user_id'] = u.id
            flash("تم إنشاء حسابك بنجاح 🌴", "success")
            return redirect(url_for('index'))
        else:
            u = User.query.filter_by(phone=phone).first()
            if u and check_password_hash(u.password_hash, password):
                session['user_id'] = u.id
                return redirect(url_for('index'))
            flash("رقم الجوال أو كلمة المرور غير صحيحة.", "error")
    return render_template('auth.html')

@app.route('/logout')
def logout():
    session.pop('user_id', None)
    return redirect(url_for('index'))

@app.route('/account')
def account():
    if 'user_id' not in session:
        return redirect(url_for('auth'))
    user = User.query.get_or_404(session['user_id'])
    return render_template('account.html', user=user)

@app.route('/change_password', methods=['POST'])
def change_password():
    if 'user_id' not in session:
        return jsonify({"error": "Unauthorized"}), 401
    user = User.query.get_or_404(session['user_id'])
    current_password = request.form.get('current_password', '')
    new_password = request.form.get('new_password', '')
    confirm_password = request.form.get('confirm_password', '')
    if not check_password_hash(user.password_hash, current_password):
        flash("كلمة المرور الحالية غير صحيحة.", "error")
        return redirect(url_for('account'))
    if new_password != confirm_password:
        flash("كلمتا المرور الجديدتان غير متطابقتين.", "error")
        return redirect(url_for('account'))
    if len(new_password) < 6:
        flash("كلمة المرور الجديدة يجب أن تكون 6 أحرف على الأقل.", "error")
        return redirect(url_for('account'))
    user.password_hash = generate_password_hash(new_password)
    db.session.commit()
    flash("تم تغيير كلمة المرور بنجاح!", "success")
    return redirect(url_for('account'))

@app.route('/delete_account', methods=['POST'])
def delete_account():
    if 'user_id' not in session:
        return jsonify({"error": "Unauthorized"}), 401
    user = User.query.get_or_404(session['user_id'])
    password = request.form.get('password', '')
    if not check_password_hash(user.password_hash, password):
        flash("كلمة المرور غير صحيحة. لم يتم حذف الحساب.", "error")
        return redirect(url_for('account'))
    
    # حذف جميع البيانات المرتبطة
    Review.query.filter_by(reviewer_id=user.id).delete()
    Review.query.filter_by(seller_id=user.id).delete()
    Transaction.query.filter_by(seller_id=user.id).delete()
    Ad.query.filter_by(seller_id=user.id).delete()
    db.session.delete(user)
    db.session.commit()
    session.pop('user_id', None)
    flash("تم حذف حسابك نهائياً.", "success")
    return redirect(url_for('index'))

@app.route('/add_ad', methods=['GET', 'POST'])
def add_ad():
    if 'user_id' not in session:
        return redirect(url_for('auth'))
    if request.method == 'POST':
        images = []
        for file in request.files.getlist('images'):
            if file and file.filename:
                r = cloudinary.uploader.upload(file, folder="roshna_ads",
                    transformation=[{"width":800,"crop":"limit"},{"quality":"auto:good"},{"fetch_format":"auto"}])
                images.append(r['secure_url'])
        new_ad = Ad(
            title=request.form.get('title'),
            description=request.form.get('description'),
            price=float(request.form.get('price') or 0),
            ad_type=request.form.get('ad_type', 'sale'),
            category_id=int(request.form.get('category_id')),
            location_id=int(request.form.get('location_id')),
            has_delivery=bool(request.form.get('has_delivery')),
            images=",".join(images), seller_id=session['user_id'])
        db.session.add(new_ad); db.session.commit()
        flash("تم نشر الإعلان بنجاح!", "success")
        return redirect(url_for('index'))
    return render_template('add_ad.html', categories=Category.query.all(), locations=Location.query.all())

@app.route('/ad/<int:ad_id>')
def ad_detail(ad_id):
    ad = Ad.query.get_or_404(ad_id)
    seller = User.query.get(ad.seller_id)
    reviews = Review.query.filter_by(ad_id=ad_id).order_by(Review.created_at.desc()).all()
    avg_rating = db.session.query(db.func.avg(Review.rating)).filter_by(seller_id=ad.seller_id).scalar() or 0
    current_user = User.query.get(session['user_id']) if 'user_id' in session else None
    has_reviewed = False
    if current_user:
        has_reviewed = Review.query.filter_by(reviewer_id=current_user.id, ad_id=ad_id).first() is not None
    return render_template('ad_detail.html', ad=ad, seller=seller, reviews=reviews,
                          avg_rating=round(avg_rating, 1), lang=session.get('lang','ar'),
                          IBAN=IBAN, current_user=current_user, has_reviewed=has_reviewed)

@app.route('/review/<int:ad_id>', methods=['POST'])
def submit_review(ad_id):
    if 'user_id' not in session:
        return jsonify({"error": "Unauthorized"}), 401
    ad = Ad.query.get_or_404(ad_id)
    if ad.seller_id == session['user_id']:
        flash("لا يمكنك تقييم نفسك.", "error")
        return redirect(url_for('ad_detail', ad_id=ad_id))
    if ad.status != 'sold':
        flash("لا يمكن التقييم إلا بعد إتمام البيع.", "error")
        return redirect(url_for('ad_detail', ad_id=ad_id))
    existing = Review.query.filter_by(reviewer_id=session['user_id'], ad_id=ad_id).first()
    if existing:
        flash("لقد قيّمت هذا البائع مسبقاً.", "error")
        return redirect(url_for('ad_detail', ad_id=ad_id))
    rating = int(request.form.get('rating', 0))
    if rating < 1 or rating > 5:
        flash("التقييم يجب أن يكون بين 1 و 5.", "error")
        return redirect(url_for('ad_detail', ad_id=ad_id))
    comment = request.form.get('comment', '').strip()
    review = Review(reviewer_id=session['user_id'], seller_id=ad.seller_id,
                    ad_id=ad_id, rating=rating, comment=comment)
    db.session.add(review); db.session.commit()
    flash("تم إرسال تقييمك بنجاح!", "success")
    return redirect(url_for('ad_detail', ad_id=ad_id))

@app.route('/mark_sold/<int:ad_id>', methods=['POST'])
def mark_sold(ad_id):
    if 'user_id' not in session:
        return jsonify({"error": "Unauthorized"}), 401
    ad = Ad.query.get_or_404(ad_id)
    if ad.seller_id != session['user_id']:
        return jsonify({"error": "Forbidden"}), 403
    final_price = float(request.form.get('final_price', ad.price))
    tx = Transaction(ad_id=ad.id, seller_id=ad.seller_id, final_price=final_price,
                     commission_amount=round(final_price*COMMISSION_RATE,2),
                     ref_number=generate_ref(), status='pending')
    ad.status = 'sold'
    db.session.add(tx); db.session.commit()
    return jsonify({"success": True, "tx_id": tx.id, "ref": tx.ref_number,
                    "commission": tx.commission_amount, "iban": IBAN})

@app.route('/upload_receipt/<int:tx_id>', methods=['POST'])
def upload_receipt(tx_id):
    if 'user_id' not in session:
        return redirect(url_for('auth'))
    tx = Transaction.query.get_or_404(tx_id)
    if tx.seller_id != session['user_id']:
        return jsonify({"error": "Forbidden"}), 403
    file = request.files.get('receipt')
    if file and file.filename:
        r = cloudinary.uploader.upload(file, folder="roshna_receipts", resource_type="auto")
        tx.receipt_url = r['secure_url']; db.session.commit()
        flash("تم رفع الإيصال وهو قيد المراجعة.", "success")
    return redirect(url_for('ad_detail', ad_id=tx.ad_id))

@app.route('/terms')
def terms():
    content = get_setting('terms_and_conditions', '<p>لم يتم تحديد الشروط والأحكام بعد.</p>')
    return render_template('terms.html', content=content, lang=session.get('lang', 'ar'))

@app.route('/admin')
def admin():
    if 'user_id' not in session:
        return redirect(url_for('auth'))
    if User.query.get(session['user_id']).role != 'admin':
        return "غير مصرّح", 403
    stats = {
        'users': User.query.count(),
        'active_ads': Ad.query.filter_by(status='active').count(),
        'pending_commissions': Transaction.query.filter_by(status='pending').count(),
        'total_commission_value': db.session.query(db.func.sum(Transaction.commission_amount)).filter_by(status='approved').scalar() or 0,
    }
    return render_template('admin.html', stats=stats, transactions=Transaction.query.order_by(Transaction.created_at.desc()).all())

@app.route('/admin/settings', methods=['GET', 'POST'])
def admin_settings():
    if 'user_id' not in session:
        return redirect(url_for('auth'))
    if User.query.get(session['user_id']).role != 'admin':
        return "غير مصرّح", 403
    if request.method == 'POST':
        terms_content = request.form.get('terms_content', '')
        privacy_content = request.form.get('privacy_content', '')
        terms_setting = SiteSettings.query.filter_by(key='terms_and_conditions').first()
        privacy_setting = SiteSettings.query.filter_by(key='privacy_policy').first()
        if terms_setting:
            terms_setting.value = terms_content
        else:
            db.session.add(SiteSettings(key='terms_and_conditions', value=terms_content))
        if privacy_setting:
            privacy_setting.value = privacy_content
        else:
            db.session.add(SiteSettings(key='privacy_policy', value=privacy_content))
        db.session.commit()
        flash("تم تحديث الشروط والأحكام وسياسة الخصوصية.", "success")
        return redirect(url_for('admin_settings'))
    terms_content = get_setting('terms_and_conditions', '')
    privacy_content = get_setting('privacy_policy', '')
    return render_template('admin_settings.html', terms_content=terms_content, privacy_content=privacy_content)

@app.route('/admin/approve_tx/<int:tx_id>')
def approve_tx(tx_id):
    if 'user_id' not in session or User.query.get(session['user_id']).role != 'admin':
        return "غير مصرّح", 403
    tx = Transaction.query.get_or_404(tx_id)
    tx.status = 'approved'; tx.seller.is_trusted = True
    db.session.commit()
    return redirect(url_for('admin'))

@app.route('/toggle_lang')
def toggle_lang():
    session['lang'] = 'en' if session.get('lang') == 'ar' else 'ar'
    return redirect(request.referrer or url_for('index'))

# تهيئة آمنة عند الاستيراد
try:
    if os.getenv('SKIP_DB_INIT') != '1':
        init_db()
except Exception as e:
    print("DB init deferred:", e)

if __name__ == '__main__':
    init_db()
    app.run(debug=(os.getenv('FLASK_ENV') != 'production'), port=5000)