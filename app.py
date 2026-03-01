from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify
from pymongo import MongoClient
from bson import ObjectId
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps
import datetime
import logging
import schedule
import time
import threading
import re
import secrets

app = Flask(__name__)
app.secret_key = 'your_secret_key'
app.config['SESSION_COOKIE_SECURE'] = True  # Only send over HTTPS
app.config['SESSION_COOKIE_HTTPONLY'] = True  # Prevent JavaScript access
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'  # CSRF protection
app.config['PERMANENT_SESSION_LIFETIME'] = datetime.timedelta(hours=24)  # 24-hour session timeout
app.config['SESSION_REFRESH_EACH_REQUEST'] = True  # Refresh session timeout on each request

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# MongoDB setup
client = MongoClient('mongodb://localhost:27017/')
db = client['login_db']
users_collection = db['users']
products_collection = db['products']
carts_collection = db['carts']
orders_collection = db['orders']
sell_back_requests_collection = db['sell_back_requests']
sell_back_history_collection = db['sell_back_history']
scheduled_orders_collection = db['scheduled_orders']
profiles_collection = db['profiles']

# Scheduler setup
scheduler_running = False
scheduler_thread = None
scheduler_lock = threading.Lock()

# Session tracking
active_sessions = {}  # Track active sessions

def login_required(f):
    """Decorator to require login for a route."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'username' not in session:
            flash("Please log in to access this page.", "error")
            return redirect(url_for('home'))
        return f(*args, **kwargs)
    return decorated_function

def admin_required(f):
    """Decorator to require admin login for a route."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'admin' not in session:
            flash("Admin login required.", "error")
            return redirect(url_for('home'))
        return f(*args, **kwargs)
    return decorated_function

@app.before_request
def session_management():
    """Manage session timeout and validation."""
    session.permanent = True
    app.permanent_session_lifetime = datetime.timedelta(hours=24)
    
    # Check if user has an active session
    if 'username' in session:
        if 'session_id' not in session:
            session['session_id'] = secrets.token_hex(16)
        
        if 'login_time' not in session:
            session['login_time'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        
        # Check session timeout (24 hours)
        try:
            login_time_str = session.get('login_time')
            if login_time_str:
                login_time = datetime.datetime.fromisoformat(login_time_str)
                if datetime.datetime.now(datetime.timezone.utc) - login_time > datetime.timedelta(hours=24):
                    session.clear()
                    flash("Your session has expired. Please log in again.", "warning")
                    return redirect(url_for('home'))
        except (ValueError, TypeError):
            # Invalid datetime format, reset login time
            session['login_time'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    
    # Check if admin has an active session
    if 'admin' in session:
        if 'admin_session_id' not in session:
            session['admin_session_id'] = secrets.token_hex(16)
        
        if 'admin_login_time' not in session:
            session['admin_login_time'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        
        # Check admin session timeout (24 hours)
        try:
            admin_login_time_str = session.get('admin_login_time')
            if admin_login_time_str:
                admin_login_time = datetime.datetime.fromisoformat(admin_login_time_str)
                if datetime.datetime.now(datetime.timezone.utc) - admin_login_time > datetime.timedelta(hours=24):
                    session.clear()
                    flash("Your admin session has expired. Please log in again.", "warning")
                    return redirect(url_for('home'))
        except (ValueError, TypeError):
            # Invalid datetime format, reset login time
            session['admin_login_time'] = datetime.datetime.now(datetime.timezone.utc).isoformat()

def run_scheduler():
    """Run the schedule loop in a separate thread."""
    global scheduler_running
    logger.debug("run_scheduler: Starting scheduler loop")
    while scheduler_running:
        schedule.run_pending()
        time.sleep(1)  # Sleep to avoid high CPU usage
    logger.debug("run_scheduler: Exiting scheduler loop")

def get_user_purchased_items(username):
    """Get all products purchased by a user with quantities and available sell back qty."""
    try:
        # Get all orders for this user
        user_orders = list(orders_collection.find({'username': username}))
        
        # Calculate total quantity purchased per product
        purchased_items = {}
        for order in user_orders:
            for item in order.get('items', []):
                product_id = item.get('product_id')
                quantity = item.get('quantity', 0)
                if product_id in purchased_items:
                    purchased_items[product_id]['total_purchased'] += quantity
                else:
                    purchased_items[product_id] = {'total_purchased': quantity}
        
        # Get already sold back quantity per product
        sell_back_history = list(sell_back_history_collection.find({'user_id': username}))
        for history_item in sell_back_history:
            product_id = history_item.get('product_id', history_item.get('product_name'))
            quantity = history_item.get('quantity', 0)
            if product_id in purchased_items:
                purchased_items[product_id]['total_sold_back'] = purchased_items[product_id].get('total_sold_back', 0) + quantity
        
        # Calculate available quantity for sell back
        for product_id in purchased_items:
            total_purchased = purchased_items[product_id]['total_purchased']
            total_sold_back = purchased_items[product_id].get('total_sold_back', 0)
            purchased_items[product_id]['available_for_sellback'] = max(0, total_purchased - total_sold_back)
        
        return purchased_items
    except Exception as e:
        logger.error(f"Error getting purchased items for {username}: {e}")
        return {}

def process_scheduled_orders():
    """Process all scheduled orders that need to run"""
    try:
        now = datetime.datetime.now()
        logger.info(f"Checking scheduled orders at {now}")
        scheduled_orders = list(scheduled_orders_collection.find({
            'schedule_interval': {'$gt': 0},
            'next_run': {'$lte': now}
        }))
        
        if scheduled_orders:
            logger.info(f"Processing {len(scheduled_orders)} orders: {[str(order['_id']) for order in scheduled_orders]}")
        else:
            logger.info("No scheduled orders to process")
            
        for scheduled_order in scheduled_orders:
            logger.info(f"Processing order {scheduled_order['_id']} with interval {scheduled_order['schedule_interval']} minutes")
            orders_collection.insert_one({
                'username': scheduled_order['username'],
                'items': list(scheduled_order['items']),
                'total': scheduled_order['total'],
                'status': 'Scheduled',
                'scheduled_from': scheduled_order['_id'],
                'created_at': now
            })
            
            scheduled_orders_collection.update_one(
                {'_id': scheduled_order['_id']},
                {'$set': {
                    'last_run': now,
                    'next_run': now + datetime.timedelta(minutes=scheduled_order['schedule_interval'])
                }}
            )
            logger.info(f"Updated last_run and next_run for order {scheduled_order['_id']}")
    except Exception as e:
        logger.error(f"Error in scheduler job: {e}")

@app.route('/scheduler/start')
def start_scheduler_route():
    global scheduler_running, scheduler_thread
    if 'username' not in session:
        flash("Please login first", "error")
        return redirect(url_for('home'))
    
    with scheduler_lock:
        if not scheduler_running:
            schedule.clear()
            schedule.every(5).seconds.do(process_scheduled_orders)
            scheduler_running = True
            scheduler_thread = threading.Thread(target=run_scheduler, daemon=True)
            scheduler_thread.start()
            logger.info("Scheduler started")
            flash("Auto-order scheduler has been started", "success")
        else:
            logger.debug("Scheduler start attempted but already running")
            flash("Scheduler is already running", "info")
    
    return redirect(url_for('view_orders'))

@app.route('/scheduler/stop')
def stop_scheduler_route():
    global scheduler_running, scheduler_thread
    if 'username' not in session:
        flash("Please login first", "error")
        return redirect(url_for('home'))
    
    with scheduler_lock:
        if scheduler_running:
            scheduler_running = False
            schedule.clear()
            if scheduler_thread:
                scheduler_thread = None
            logger.info("Scheduler stopped")
            flash("Scheduler successfully stopped", "success")
        else:
            logger.debug("Scheduler stop attempted but not running")
            flash("Scheduler is not running", "info")
    
    return redirect(url_for('view_orders'))

@app.route('/scheduler/status')
def scheduler_status():
    global scheduler_running
    with scheduler_lock:
        pending_jobs = schedule.get_jobs()
        status = {
            'running': scheduler_running,
            'jobs': [
                {
                    'id': 'process_scheduled_orders',
                    'next_run_time': str(job.next_run) if job else 'Pending'
                }
                for job in pending_jobs
            ]
        }
    logger.debug(f"Scheduler status: {status}")
    return jsonify(status)

@app.route('/cancel_scheduled_order/<schedule_id>')
def cancel_scheduled_order(schedule_id):
    if 'username' not in session:
        flash("Please log in to cancel a scheduled order.", "error")
        return redirect(url_for('home'))
    
    try:
        scheduled_order = scheduled_orders_collection.find_one({
            '_id': ObjectId(schedule_id),
            'username': session['username']
        })
        
        if scheduled_order:
            scheduled_orders_collection.delete_one({'_id': ObjectId(schedule_id)})
            flash("Scheduled order has been cancelled.", "success")
        else:
            flash("Scheduled order not found or you don't have permission to cancel it.", "error")
    except Exception as e:
        logger.error(f"Error cancelling scheduled order: {e}")
        flash("An error occurred while cancelling the scheduled order.", "error")
    
    return redirect(url_for('view_orders'))

@app.teardown_appcontext
def shutdown_scheduler(exception=None):
    global scheduler_running, scheduler_thread
    logger.debug("teardown_appcontext called")

@app.route('/')
def home():
    return render_template('login.html')

@app.route('/login', methods=['POST'])
def login():
    username = request.form['username']
    password = request.form['password']

    if username == 'admin' and password == 'admin123':
        session['admin'] = username
        session['admin_login_time'] = datetime.datetime.now()
        session['admin_session_id'] = secrets.token_hex(16)
        session['admin_ip'] = request.remote_addr
        flash('Admin login successful!', 'success')
        logger.info(f"Admin login successful from IP: {request.remote_addr}")
        return redirect(url_for('admin_dashboard'))

    user = users_collection.find_one({'username': username})
    if user and check_password_hash(user['password'], password):
        session['username'] = username
        session['login_time'] = datetime.datetime.now()
        session['session_id'] = secrets.token_hex(16)
        session['user_ip'] = request.remote_addr
        flash('User login successful!', 'success')
        logger.info(f"User '{username}' logged in from IP: {request.remote_addr}")
        return redirect(url_for('dashboard'))
    else:
        flash('Invalid credentials.', 'error')
        logger.warning(f"Failed login attempt for username: {username} from IP: {request.remote_addr}")
        return redirect(url_for('home'))

@app.route('/logout')
def logout():
    username = session.get('username', 'Unknown')
    admin = session.get('admin', None)
    session.clear()
    if admin:
        logger.info(f"Admin '{admin}' logged out")
    else:
        logger.info(f"User '{username}' logged out")
    flash('You have been logged out.', 'info')
    return redirect(url_for('home'))

@app.route('/register')
def register():
    return render_template('register.html')

@app.route('/register_user', methods=['POST'])
def register_user():
    username = request.form['username']
    password = request.form['password']
    if users_collection.find_one({'username': username}):
        flash('Username already exists. Choose a different one.', 'error')
        return redirect(url_for('register'))
    hashed_password = generate_password_hash(password)
    users_collection.insert_one({'username': username, 'password': hashed_password})
    flash('Registered successfully! Please login.', 'success')
    return redirect(url_for('home'))

@app.route('/dashboard')
@login_required
def dashboard():
    products = list(products_collection.find())
    return render_template('index.html', username=session['username'], products=products)

@app.route('/add_to_cart', methods=['POST'])
@login_required
def add_to_cart():
    product_id = request.form.get('product_id')
    if product_id:
        username = session['username']
        product = products_collection.find_one({'_id': ObjectId(product_id)})
        if product:
            cart = carts_collection.find_one({'username': username})
            if cart:
                item_exists = False
                for item in cart.get('items', []):
                    if item.get('product_id') == product_id:
                        item['quantity'] = item.get('quantity', 0) + 1
                        item_exists = True
                        break
                if not item_exists:
                    cart['items'] = cart.get('items', []) + [{'product_id': product_id, 'quantity': 1}]
                carts_collection.update_one({'username': username}, {'$set': {'items': cart['items']}}, upsert=True)
            else:
                carts_collection.insert_one({'username': username, 'items': [{'product_id': product_id, 'quantity': 1}]})
            flash(f"{product['name']} added to cart!", 'success')
        else:
            flash("Product not found.", 'error')
    return redirect(url_for('dashboard'))

@app.route('/order')
@login_required
def order():
    cart = carts_collection.find_one({'username': session['username']})
    items = []
    grand_total = 0

    if cart and 'items' in cart:
        for item_data in cart['items']:
            product = products_collection.find_one({'_id': ObjectId(item_data['product_id'])})
            if product:
                quantity = item_data.get('quantity', 0)
                total = product['price'] * quantity
                print(grand_total, total)
                grand_total += total
                items.append({
                    'product_id': str(product['_id']),
                    'name': product['name'],
                    'price': product['price'],
                    'image': product['image'],
                    'quantity': quantity,
                    'total': total
                })

    return render_template('order.html', items=items, total=grand_total)

@app.route('/schedule_order', methods=['POST'])
@login_required
def schedule_order():
    try:
        interval = int(request.form.get('schedule_interval', 0))
        cart = carts_collection.find_one({'username': session['username']})

        if not cart or not cart.get('items'):
            flash('Your cart is empty. Add items to schedule an order.', 'warning')
            return redirect(url_for('order'))

        order_items = []
        order_total = 0
        
        for item_data in cart['items']:
            product = products_collection.find_one({'_id': ObjectId(item_data['product_id'])})
            if product:
                quantity = item_data.get('quantity', 1)
                item_total = product['price'] * quantity
                order_total += item_total
                order_items.append({
                    'product_id': str(product['_id']),
                    'name': product['name'],
                    'price': product['price'],
                    'quantity': quantity,
                    'total': item_total
                })

        if interval == 0:
            flash('Please select a valid schedule interval.', 'warning')
            return redirect(url_for('order'))

        scheduled_orders_collection.insert_one({
            'username': session['username'],
            'items': order_items,
            'total': order_total,
            'schedule_interval': interval,
            'scheduled_at': datetime.datetime.now(),
            'last_run': None,
            'next_run': datetime.datetime.now() + datetime.timedelta(minutes=interval)
        })

        interval_display = {
            1: "1 minute",
            21600: "15 days",
            43200: "30 days",
            64800: "45 days"
        }.get(interval, f"{interval} minutes")

        carts_collection.delete_one({'username': session['username']})
        logger.info(f"User '{session['username']}' scheduled order with interval {interval}")
        flash(f'Order scheduled successfully! It will repeat every {interval_display}.', 'success')
        return redirect(url_for('view_orders'))
    
    except Exception as e:
        logger.error(f"Error scheduling order: {e}")
        flash('An error occurred while scheduling your order. Please try again.', 'error')
        return redirect(url_for('order'))

@app.route('/place_order', methods=['POST'])
@login_required
def place_order():
    cart = carts_collection.find_one({'username': session['username']})
    if not cart or not cart.get('items'):
        flash('Your cart is empty. Add items to place an order.', 'warning')
        return redirect(url_for('order'))

    try:
        order_items = []
        order_total = 0
        
        for item_data in cart['items']:
            product = products_collection.find_one({'_id': ObjectId(item_data['product_id'])})
            if product:
                quantity = item_data.get('quantity', 1)
                item_total = product['price'] * quantity
                order_total += item_total
                order_items.append({
                    'product_id': str(product['_id']),
                    'name': product['name'],
                    'price': product['price'],
                    'quantity': quantity,
                    'total': item_total
                })

        orders_collection.insert_one({
            'username': session['username'],
            'items': order_items,
            'total': order_total,
            'status': 'Placed',
            'created_at': datetime.datetime.now()
        })

        carts_collection.delete_one({'username': session['username']})
        logger.info(f"User '{session['username']}' placed order with total: {order_total}")
        flash('Order placed successfully!', 'success')
        return redirect(url_for('order_success'))
    
    except Exception as e:
        logger.error(f"Error placing order: {e}")
        flash('An error occurred while placing your order. Please try again.', 'error')
        return redirect(url_for('order'))

@app.route('/profile')
@login_required
def profile():
    username = session['username']
    profile = profiles_collection.find_one({'username': username})
    return render_template('profile.html', username=username, profile=profile)

@app.route('/profile/submit', methods=['POST'])
@login_required
def profile_submit():
    username = session['username']
    address = request.form.get('address', '').strip()
    phone_no = request.form.get('phone_no', '').strip()
    
    # Validation
    if not address:
        flash("Address is required.", "error")
        return redirect(url_for('profile'))
    
    phone_pattern = re.compile(r'^\d{10}$')  # Assuming 10-digit phone number
    if not phone_no or not phone_pattern.match(phone_no):
        flash("Please enter a valid 10-digit phone number.", "error")
        return redirect(url_for('profile'))
    
    try:
        # Upsert profile (create if doesn't exist, update if it does)
        profiles_collection.update_one(
            {'username': username},
            {'$set': {
                'address': address,
                'phone_no': phone_no,
                'updated_at': datetime.datetime.now()
            }},
            upsert=True
        )
        logger.info(f"User '{username}' updated profile")
        flash("Profile updated successfully!", "success")
    except Exception as e:
        logger.error(f"Error updating profile for {username}: {e}")
        flash("An error occurred while updating your profile.", "error")
    
    return redirect(url_for('profile'))

@app.route('/admin/user_profile', methods=['GET', 'POST'])
@admin_required
def admin_user_profile():
    profile = None
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        if not username:
            flash("Username is required.", "error")
        else:
            # Verify user exists
            user = users_collection.find_one({'username': username})
            if not user:
                flash("User not found.", "error")
            else:
                profile = profiles_collection.find_one({'username': username})
                if not profile:
                    flash("No profile found for this user.", "warning")
    
    return render_template('admin_user_profile.html', profile=profile)

@app.route('/admin/sell_back_history')
@admin_required
def admin_sell_back_history():
    try:
        history = list(sell_back_history_collection.find().sort('sell_back_date', -1))
        return render_template('admin_sell_back_history.html', history=history)
    except Exception as e:
        logger.error(f"Error fetching sell back history: {e}")
        flash("An error occurred while fetching sell back history.", "error")
        return redirect(url_for('admin_dashboard'))

@app.route('/order_success')
@login_required
def order_success():
    try:
        last_order = orders_collection.find({'username': session['username']}).sort('_id', -1).limit(1).next()
        return render_template('order_success.html', items=last_order.get('items', []), total=last_order.get('total', 0))
    except StopIteration:
        flash("No orders found.", "error")
        return redirect(url_for('dashboard'))

@app.route('/orders')
@login_required
def view_orders():
    global scheduler_running
    username = session['username']
    orders = list(orders_collection.find({'username': username}))
    scheduled_orders = list(scheduled_orders_collection.find({'username': username}))
    
    for order in orders:
        if 'created_at' not in order:
            default_date = datetime.datetime.now()
            orders_collection.update_one(
                {'_id': order['_id']},
                {'$set': {'created_at': default_date}}
            )
            order['created_at'] = default_date
        
        if 'items' not in order:
            order['items'] = []
        elif not isinstance(order['items'], list):
            order['items'] = list(order['items'])
    
    with scheduler_lock:
        pending_jobs = schedule.get_jobs()
        scheduler_running = scheduler_running and len(pending_jobs) > 0
        logger.debug(f"view_orders: scheduler_running = {scheduler_running}, pending_jobs = {len(pending_jobs)}")
    
    return render_template('order_history.html', 
                          orders=orders,
                          scheduled_orders=scheduled_orders,
                          scheduler_running=scheduler_running)

@app.route('/about')
def about():
    return render_template('About.html')

@app.route('/contact')
def contact():
    return render_template('Contact.html')

@app.route('/admin_dashboard')
@admin_required
def admin_dashboard():
    orders = list(orders_collection.find())
    return render_template('admin_dashboard.html', admin=session['admin'], orders=orders)

@app.route('/admin/add_product')
@admin_required
def admin_add_product():
    return render_template('add_product.html')

@app.route('/admin/add_product/submit', methods=['POST'])
@admin_required
def add_product_submit():
    name = request.form['name']
    category = request.form['category']
    description = request.form['description']
    price = float(request.form['price'])
    image = request.form.get('image') or "https://via.placeholder.com/300"
    has_sell_back = request.form.get('has_sell_back') == 'True'

    products_collection.insert_one({
        'name': name,
        'category': category,
        'description': description,
        'price': price,
        'image': image,
        'has_sell_back': has_sell_back
    })
    logger.info(f"Admin '{session['admin']}' added product: {name}")
    flash(f"Product '{name}' added successfully!", 'success')
    return redirect(url_for('admin_add_product'))

@app.route('/admin/sell_back')
@admin_required
def admin_sell_back():
    requests = list(sell_back_requests_collection.find({'status': 'Pending'}))
    return render_template('admin_sell_back.html', requests=requests)

@app.route('/admin/sell_back/process', methods=['POST'])
@admin_required
def admin_process_sell_back():
    request_id = request.form.get('request_id')
    sell_back_price = request.form.get('sell_back_price')

    if not request_id or not sell_back_price:
        flash("Request ID and sell back price are required.", "error")
        return redirect(url_for('admin_sell_back'))

    try:
        request_data = sell_back_requests_collection.find_one({'_id': ObjectId(request_id)})
        if not request_data:
            flash("Sell back request not found.", "error")
            return redirect(url_for('admin_sell_back'))
        
        username = request_data['user_id']
        product_id = request_data.get('product_id')
        quantity = request_data.get('quantity', 0)
        
        # Re-validate user still has available quantity (in case they sold back elsewhere)
        purchased_items = get_user_purchased_items(username)
        
        if product_id not in purchased_items:
            flash(f"User '{username}' has no purchase record for this product.", "error")
            logger.warning(f"Admin tried to process invalid sell back request {request_id}")
            return redirect(url_for('admin_sell_back'))
        
        available_qty = purchased_items[product_id].get('available_for_sellback', 0)
        if quantity > available_qty:
            flash(f"Cannot process: User only has {available_qty} units available for this product.", "error")
            logger.warning(f"Admin attempted to process invalid quantity for request {request_id}")
            return redirect(url_for('admin_sell_back'))
        
        # Process the sell back
        sell_back_history_collection.insert_one({
            'user_id': username,
            'product_id': product_id,
            'product_name': request_data['product_name'],
            'quantity': quantity,
            'sell_back_price': float(sell_back_price),
            'sell_back_date': datetime.datetime.now()
        })
        
        # Delete the request
        sell_back_requests_collection.delete_one({'_id': ObjectId(request_id)})
        
        logger.info(f"Admin '{session['admin']}' processed sell back for {request_data['product_name']} at ₹{sell_back_price}")
        flash(f"Sell back processed for {request_data['product_name']} from {username} at ₹{sell_back_price}.", "success")
    except Exception as e:
        logger.error(f"Error processing sell back: {e}")
        flash("An error occurred while processing the sell back request.", "error")

    return redirect(url_for('admin_sell_back'))

@app.route('/sell_back')
@login_required
def sell_back_request_form():
    username = session['username']
    
    # Get products user has purchased
    purchased_items = get_user_purchased_items(username)
    
    if not purchased_items:
        flash("You haven't purchased any products yet. Please order first.", "warning")
        return redirect(url_for('dashboard'))
    
    # Get full product details for purchased items that have sell_back enabled
    sellable_products = []
    for product_id, purchase_info in purchased_items.items():
        product = products_collection.find_one({'_id': ObjectId(product_id), 'has_sell_back': True})
        if product and purchase_info.get('available_for_sellback', 0) > 0:
            product['available_quantity'] = purchase_info['available_for_sellback']
            product['product_id'] = str(product['_id'])
            sellable_products.append(product)
    
    if not sellable_products:
        flash("You don't have any products available for selling back.", "info")
        return redirect(url_for('dashboard'))
    
    logger.info(f"User '{username}' accessed sell back form with {len(sellable_products)} sellable products")
    return render_template('sell_back_request.html', sellable_products=sellable_products)

@app.route('/sell_back/submit', methods=['POST'])
@login_required
def submit_sell_back_request():
    username = session['username']
    product_id = request.form.get('product_id')
    quantity_raw = request.form.get('quantity', '1')
    
    # Basic validation for required fields
    if not product_id:
        flash("No product selected for sell back.", "error")
        return redirect(url_for('sell_back_request_form'))
    
    if not ObjectId.is_valid(product_id):
        flash("Invalid product selected for sell back.", "error")
        logger.warning(f"User '{username}' submitted invalid product_id for sell back: {product_id}")
        return redirect(url_for('sell_back_request_form'))
    
    try:
        quantity = int(quantity_raw)
    except ValueError:
        flash("Invalid quantity entered.", "error")
        return redirect(url_for('sell_back_request_form'))
    
    try:
        # Validate product exists and has sell_back enabled
        product = products_collection.find_one({'_id': ObjectId(product_id), 'has_sell_back': True})
        if not product:
            flash("Invalid product for sell back.", "error")
            logger.warning(f"User '{username}' attempted to sell back invalid product: {product_id}")
            return redirect(url_for('sell_back_request_form'))
        
        # Get user's purchased items
        purchased_items = get_user_purchased_items(username)
        
        # Check if user has purchased this product
        if product_id not in purchased_items:
            flash("You haven't purchased this product. Cannot sell it back.", "error")
            logger.warning(f"User '{username}' attempted to sell back unpurchased product: {product_id}")
            return redirect(url_for('sell_back_request_form'))
        
        # Check if quantity is valid
        available_qty = purchased_items[product_id].get('available_for_sellback', 0)
        if quantity > available_qty or quantity <= 0:
            flash(f"Invalid quantity. You can sell back maximum {available_qty} units of this product.", "error")
            logger.warning(f"User '{username}' attempted to sell back {quantity} units but only {available_qty} available")
            return redirect(url_for('sell_back_request_form'))
        
        # Check if there's already a pending request for this product
        pending_request = sell_back_requests_collection.find_one({
            'user_id': username,
            'product_id': product_id,
            'status': 'Pending'
        })
        
        if pending_request:
            flash("You already have a pending sell back request for this product.", "info")
            logger.info(f"User '{username}' has pending sell back request for {product_id}")
            return redirect(url_for('sell_back_request_form'))
        
        # Submit sell back request
        sell_back_requests_collection.insert_one({
            'user_id': username,
            'product_id': product_id,
            'product_name': product['name'],
            'quantity': quantity,
            'request_date': datetime.datetime.now(),
            'status': 'Pending'
        })
        logger.info(f"User '{username}' submitted sell back request for {product['name']} (qty: {quantity})")
        flash("Your sell back request has been submitted. The admin will review it.", "success")
        return redirect(url_for('dashboard'))
    
    except ValueError:
        flash("Invalid quantity entered.", "error")
        return redirect(url_for('sell_back_request_form'))
    except Exception as e:
        logger.error(f"Error submitting sell back request for {username}: {e}")
        flash("An error occurred while submitting your sell back request.", "error")
        return redirect(url_for('sell_back_request_form'))

@app.route('/sell_back/history')
@login_required
def sell_back_history():
    history = list(sell_back_history_collection.find({'user_id': session['username']}).sort('sell_back_date', -1))
    return render_template('sell_back_history.html', history=history)

if __name__ == '__main__':
    try:
        app.run(debug=True, use_reloader=False)
    finally:
        with scheduler_lock:
            if scheduler_running:
                scheduler_running = False
                schedule.clear()
                scheduler_thread = None
                logger.info("Scheduler shut down")
        client.close()