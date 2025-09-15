# app.py
import os
from flask import Flask, render_template, request, redirect, url_for, session, jsonify, abort
from dotenv import load_dotenv
from models import db, User, Product, Order, OrderItem
from forms import RegisterForm, LoginForm
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from flask_bcrypt import Bcrypt
import stripe

load_dotenv()
app = Flask(__name__)
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'dev-secret')
app.config['SQLALCHEMY_DATABASE_URI'] = os.getenv('DATABASE_URL', 'sqlite:///shop.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db.init_app(app)
bcrypt = Bcrypt(app)

# Flask-Login
login_manager = LoginManager()
login_manager.login_view = 'login'
login_manager.init_app(app)

stripe.api_key = os.getenv('STRIPE_SECRET_KEY')
STRIPE_WEBHOOK_SECRET = os.getenv('STRIPE_WEBHOOK_SECRET')  # set this in env for verification

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

@app.before_first_request
def create_tables():
    db.create_all()
    # create a couple test products if none exist
    if Product.query.count() == 0:
        p1 = Product(name="T-shirt", description="Comfortable cotton T-shirt", price_cents=1999)
        p2 = Product(name="Coffee Mug", description="Ceramic mug", price_cents=1299)
        db.session.add_all([p1, p2])
        db.session.commit()

@app.route('/')
def index():
    products = Product.query.all()
    return render_template('index.html', products=products)

@app.route('/product/<int:product_id>')
def product_detail(product_id):
    p = Product.query.get_or_404(product_id)
    return render_template('product.html', product=p)

# --- Cart (session-based) ---
def _cart_items():
    cart = session.get('cart', {})  # {product_id: qty}
    items = []
    total = 0
    for pid_s, qty in cart.items():
        pid = int(pid_s)
        prod = Product.query.get(pid)
        if not prod: continue
        items.append({'product': prod, 'quantity': qty, 'line_total': prod.price_cents * qty})
        total += prod.price_cents * qty
    return items, total

@app.route('/cart')
def cart():
    items, total = _cart_items()
    return render_template('cart.html', items=items, total_cents=total)

@app.route('/cart/add/<int:product_id>', methods=['POST'])
def cart_add(product_id):
    qty = int(request.form.get('quantity', 1))
    cart = session.get('cart', {})
    cart[str(product_id)] = cart.get(str(product_id), 0) + qty
    session['cart'] = cart
    return redirect(url_for('cart'))

@app.route('/cart/remove/<int:product_id>', methods=['POST'])
def cart_remove(product_id):
    cart = session.get('cart', {})
    cart.pop(str(product_id), None)
    session['cart'] = cart
    return redirect(url_for('cart'))

# --- Auth routes ---
@app.route('/register', methods=['GET', 'POST'])
def register():
    form = RegisterForm()
    if form.validate_on_submit():
        if User.query.filter_by(email=form.email.data).first():
            form.email.errors.append('Email already registered')
        else:
            pw_hash = bcrypt.generate_password_hash(form.password.data).decode('utf-8')
            user = User(email=form.email.data, name=form.name.data, password_hash=pw_hash)
            db.session.add(user)
            db.session.commit()
            login_user(user)
            return redirect(url_for('index'))
    return render_template('register.html', form=form)

@app.route('/login', methods=['GET', 'POST'])
def login():
    form = LoginForm()
    if form.validate_on_submit():
        u = User.query.filter_by(email=form.email.data).first()
        if u and bcrypt.check_password_hash(u.password_hash, form.password.data):
            login_user(u)
            return redirect(url_for('index'))
        else:
            form.password.errors.append('Invalid credentials')
    return render_template('login.html', form=form)

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('index'))

# --- Checkout: create Stripe Checkout Session ---
@app.route('/create-checkout-session', methods=['POST'])
def create_checkout_session():
    items, total = _cart_items()
    if not items:
        return jsonify({'error': 'Cart empty'}), 400

    line_items = []
    for it in items:
        p = it['product']
        line_items.append({
            'price_data': {
                'currency': p.currency,
                'unit_amount': p.price_cents,
                'product_data': {
                    'name': p.name,
                    'description': (p.description or '')[:200],
                },
            },
            'quantity': it['quantity']
        })

    # create an Order record with status 'created'
    order = Order(user_id=current_user.id if current_user.is_authenticated else None,
                  total_cents=total, status='created')
    db.session.add(order)
    db.session.commit()

    session_obj = stripe.checkout.Session.create(
        payment_method_types=['card'],
        mode='payment',
        line_items=line_items,
        success_url=url_for('checkout_success', _external=True) + '?session_id={CHECKOUT_SESSION_ID}',
        cancel_url=url_for('cart', _external=True),
        metadata={'order_id': str(order.id)}
    )

    # store stripe session id on order
    order.stripe_session_id = session_obj.id
    db.session.commit()

    return jsonify({'url': session_obj.url})

@app.route('/checkout-success')
def checkout_success():
    sess_id = request.args.get('session_id')
    return render_template('checkout_success.html', session_id=sess_id)

# --- Webhook to verify payment & mark order paid ---
@app.route('/webhook', methods=['POST'])
def webhook_received():
    payload = request.data
    sig_header = request.headers.get('Stripe-Signature', None)
    if STRIPE_WEBHOOK_SECRET:
        try:
            ev = stripe.Webhook.construct_event(payload, sig_header, STRIPE_WEBHOOK_SECRET)
        except ValueError:
            return 'Invalid payload', 400
        except stripe.error.SignatureVerificationError:
            return 'Invalid signature', 400
        event = ev
    else:
        # If you haven't set a webhook secret while testing, accept events (not recommended for prod)
        event = request.get_json()

    if event['type'] == 'checkout.session.completed':
        sess = event['data']['object']
        stripe_session_id = sess.get('id')
        metadata = sess.get('metadata', {})
        order_id = metadata.get('order_id')
        if order_id:
            order = Order.query.get(int(order_id))
        else:
            order = Order.query.filter_by(stripe_session_id=stripe_session_id).first()
        if order:
            order.status = 'paid'
            db.session.commit()
    return '', 200

if __name__ == '__main__':
    app.run(debug=True)
