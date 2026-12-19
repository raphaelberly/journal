import logging
import re
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, UTC
from math import ceil
from os import makedirs, path
from threading import Thread
from typing import Optional
from urllib.parse import urlsplit

from flask import render_template, request, url_for, flash, send_from_directory
from flask_login import login_user, logout_user, login_required, current_user
from flask_wtf.csrf import CSRFError
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from markupsafe import Markup
from sqlalchemy import func, cast, Integer, case, and_, or_
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash
from werkzeug.utils import redirect

from app import app
from app import db, login
from app.converters import TitleConverter
from app.dbutils import upsert_title_metadata, async_execute_text, execute_text
from app.forms import RegistrationForm
from app.graphutils import plot_distribution, plot_cumulative, plot_calendar, plot_scatter, \
    cleanup_distribution_plots
from app.models import Record, Title, Top, WatchlistItem, User, Person, BlacklistItem, DUMMY_PASSWORD_HASH
from app.titles import TitleCollector
from lib.overseerr import Overseerr
from lib.push import Push
from lib.tmdb import Tmdb
from lib.tools import get_time_ago_string, get_time_spent_string, read_config, utcnow

CURRENT_DIR = path.dirname(path.abspath(__file__))
# Logins are written to their own file, read by the Pi's fail2ban `journal-login` jail: keep the line format in sync
LOGIN_LOG_PATH = path.join(path.dirname(CURRENT_DIR), 'log', 'app_logins.log')
# Most recos a page lists, whatever the query string asks: each one costs a call to TMDb and one to Overseerr, made
# one after the other (~180 ms on the Pi)
MAX_RECOS = 50
# Invitation links are signed rather than stored, so one may serve several friends until it expires, a week later
# (in seconds: itsdangerous takes no timedelta)
INVITE_MAX_AGE = 7 * 24 * 60 * 60
# Fewest posters the Retrospective shows as a grid: below that, a few big posters do not make a mosaic
MIN_POSTERS = 12
# Fewest movies a year needs to be the highest or lowest of Statistics, below that its averages mean little
MIN_YEAR_MOVIES = 10
invite_serializer = URLSafeTimedSerializer(app.secret_key, salt='invite')

title_collector = TitleCollector()
overseerr = Overseerr()
plex_executor = ThreadPoolExecutor(1, thread_name_prefix='plex')

# Open the login log on the first login only (delay): the backup, run as root, imports this module too, and a file
# it created would be out of the app's reach
login_logger = logging.getLogger('journal.logins')
makedirs(path.dirname(LOGIN_LOG_PATH), exist_ok=True)
login_handler = logging.FileHandler(LOGIN_LOG_PATH, delay=True)
login_handler.setFormatter(logging.Formatter('%(asctime)s %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
login_logger.addHandler(login_handler)
login_logger.setLevel(logging.INFO)
login_logger.propagate = False

def intersect(a, b):
    # Keep the order of b (unlike a set, whose order changes with each process), so that the providers of the
    # user always show in the order of the settings page
    return [item for item in b if item in a]


# Add zip support for jinja2
app.jinja_env.globals.update(zip=zip)
app.jinja_env.globals.update(intersect=intersect)


def redirect_back():
    # Go back to the page the request came from, if it is one of ours: any site linking here sets the Referer, so
    # following it blindly would send the visitor wherever that site wants
    if request.referrer and urlsplit(request.referrer).netloc == request.host:
        return redirect(request.referrer)
    return redirect(url_for('search'))


@app.errorhandler(CSRFError)
def handle_csrf_error(e):
    flash('Your session expired, please try again', category='error')
    return redirect_back()


@app.errorhandler(Exception)
def handle_exceptions(e):
    # Leave a missing static file a plain 404: the browser fetched it in the background, so
    # a flash would only show up, unexplained, on the next page
    if isinstance(e, HTTPException) and request.endpoint == 'static':
        return e
    flash('Wops, something went wrong', category='error')
    app.logger.error(traceback.format_exc())
    return redirect_back()


def get_post_result(key):
    return request.form.to_dict()[key]


# Push a message to the owner's phone
def notify(message):
    # From a thread: the Pushover client waits for its server without a timeout, and a failure must not fail the
    # request that sent it
    def send():
        try:
            Push(**read_config('config/credentials.yaml')['push']).send_message(message, title='Journal')
        except Exception:
            app.logger.error(traceback.format_exc())
    Thread(target=send, daemon=True).start()


# Address of the browser, as seen by haproxy
def client_ip():
    # haproxy adds its own X-Forwarded-For header last: earlier values come from the client and can be forged
    forwarded = request.headers.get('X-Forwarded-For')
    if forwarded:
        return forwarded.split(',')[-1].strip()
    # Not behind haproxy (dev server)
    return request.remote_addr


@app.route('/favicon.ico')
def favicon():
    return send_from_directory(path.join(app.root_path, 'static'), 'images/favicon.ico', mimetype='image/vnd.microsoft.icon')


@app.route('/error')
@login_required
def error():
    raise Exception('A test exception was raised')


# Load functions to be used in Jinja into Context processor
@app.context_processor
def utility_processor():

    # Show the date as the user last chose, relative or absolute, keeping the other form for dates.js to swap on tap.
    # Inline, it reads in a sentence ("watched 2 days ago", "watched on Feb 2, 2026"). Never put it in a link
    def format_date(dt, inline=False):
        relative, absolute = get_time_ago_string(dt), f'{dt:%b} {dt.day}, {dt.year}'
        if inline:
            relative, absolute = relative.lower(), f'on {absolute}'
        if current_user.absolute_dates:
            return Markup(f'<span class="date absolute" data-alt="{relative}">{absolute}</span>')
        return Markup(f'<span class="date" data-alt="{absolute}">{relative}</span>')

    def format_timespan(minutes):
        return get_time_spent_string(minutes)

    # The retrospective of a year opens in December and stays until the end of January, else None
    def retrospective_year():
        if date.today().month in (12, 1):
            return (date.today() - timedelta(days=31)).year

    return dict(format_date=format_date, format_timespan=format_timespan, retrospective_year=retrospective_year)


# Redirect all auth failures to login page
@login.unauthorized_handler
def unauthorized_callback():
    return redirect(url_for('login'))


@app.route('/login', methods=['GET', 'POST'])
def login():

    if current_user.is_authenticated:
        return redirect(url_for('search'))

    metadata = {}
    if request.method == 'POST':
        if 'username' in request.form:
            # Accept the username or the email, whatever the case. Several accounts may match an
            # email (or differ only by case), so keep the one the password opens
            username = get_post_result('username').strip()
            password = get_post_result('password')
            users = User.query.filter(or_(
                func.lower(User.username) == username.lower(),
                func.lower(User.email) == username.lower(),
            )).all()
            user = next((user for user in users if user.check_password(password)), None)
            if not users:
                # Check a hash all the same, so that the time taken does not tell which usernames exist
                check_password_hash(DUMMY_PASSWORD_HASH, password)
            if user is None:
                login_logger.warning(f'Failed login from {client_ip()}')
                # Render rather than redirect, to keep the username in its field
                metadata = {'username': username, 'error': 'Wrong username or password'}
            else:
                # Upgrade the hashes made before the switch to scrypt, now that the password is at hand
                if user.password_needs_rehash:
                    user.set_password(password)
                    db.session.commit()
                login_logger.info(f'Successful login for {user.username} from {client_ip()}')
                login_user(user, remember=True, duration=timedelta(days=90))
                flash(f'Welcome, {user.username}!', category='success')
                return redirect(url_for('search'))

    return render_template('login.html', payload={}, metadata=metadata)


@app.route('/signup', methods=['GET', 'POST'])
def signup():

    if current_user.is_authenticated:
        return redirect(url_for('search'))

    # Sign up only with an invitation link: it holds the id of the inviter, signed, which must still have the right to
    # invite (taking it away voids every link the account sent). The form posts to the same URL, link included
    try:
        inviter_id = invite_serializer.loads(request.args.get('invite', ''), max_age=INVITE_MAX_AGE)
    except SignatureExpired:
        flash('This invitation has expired, ask for a new one', category='error')
        return redirect(url_for('login'))
    except BadSignature:
        inviter_id = None
    inviter = db.session.get(User, inviter_id) if inviter_id is not None else None
    if inviter is None or not inviter.can_invite:
        flash('Sign-up is by invitation only', category='error')
        return redirect(url_for('login'))

    form = RegistrationForm()
    if form.validate_on_submit():
        user = User(form.username.data, form.password.data, form.email.data, invited_by=inviter.id)
        db.session.add(user)
        db.session.commit()
        notify(f'New account: {user.username}, invited by {inviter.username}')
        login_user(user, remember=True, duration=timedelta(days=90))
        flash(f'Welcome, {user.username}!', category='success')
        return redirect(url_for('search'))

    return render_template('signup.html', form=form)


@app.route('/logout', methods=['POST'])
def logout():
    # Reset the session token: it logs the account out of every device, stolen cookies included
    if current_user.is_authenticated:
        current_user.reset_session_token()
        db.session.commit()
    logout_user()
    flash('You were logged out of all your devices', category='success')
    return redirect(url_for('login'))


@app.route('/recent', methods=['GET'])
@login_required
def recent():

    nb_recent = Record.query \
        .filter(Record.user_id == current_user.id) \
        .filter(Record.include_in_recent == True) \
        .count()

    query = db.session \
        .query(Record, Title) \
        .select_from(Record).join(Title) \
        .filter(Record.user_id == current_user.id) \
        .filter(Record.include_in_recent == True) \
        .order_by(Record.date.desc(), Record.insert_datetime_utc.desc())

    nb_results = int(request.args.get('nb_results', 20))
    query = query.limit(nb_results)

    payload = [(record.export(), title.export(current_user.language)) for record, title in query.all()]
    show_more_button = nb_recent > len(payload)
    metadata = {
        'scroll_to': int(float(request.args.get('scroll_to', 0))),
        'show_more_button': show_more_button,
    }
    return render_template('recent.html', payload=payload, metadata=metadata)


def get_number_suffix(number):
    if 10 <= number % 100 <= 20:
        suffix = 'th'
    else:
        suffix = {1: 'st', 2: 'nd', 3: 'rd'}.get(number % 10, 'th')
    return suffix


def add_rank_and_suffix(item, rank):
    item = item._asdict()
    item['rank'] = rank
    item['suffix'] = get_number_suffix(rank)
    return item

def generate_dist_images(grade_dist: dict, decade_dist: dict, country_dist: Optional[dict] = None,
                         daily_counts: Optional[dict] = None, year: Optional[int] = None,
                         ratings: Optional[list] = None) -> dict:
    # Name the files after the user id, never the username, which is user input. The underscore keeps the cleanup
    # of user 1 off the files of user 12
    prefix = f'generated/{current_user.id}_'
    # Cleanup previous grade distribution plots
    cleanup_distribution_plots(path.join(CURRENT_DIR, f'static/{prefix}'))
    # Nothing to plot for an empty distribution: skip it, the template hides the missing chart
    images = {}
    timestamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    # Generate new grade distribution plot
    if grade_dist:
        images['grade_dist'] = f'{prefix}{timestamp}_grade_dist.svg'
        plot_distribution(
            key_values=grade_dist,
            path=path.join(CURRENT_DIR, f'static/{images["grade_dist"]}'),
            force_range=list(range(1, 11))
        )
    # Generate new decade distribution plot
    if decade_dist:
        images['decade_dist'] = f'{prefix}{timestamp}_decade_dist.svg'
        plot_distribution(
            key_values=decade_dist,
            path=path.join(CURRENT_DIR, f'static/{images["decade_dist"]}'),
            force_range=list(range(min(decade_dist.keys()), max(decade_dist.keys()) + 10, 10))
        )
    # Generate new country distribution plot, keeping the countries in their given order
    if country_dist:
        images['country_dist'] = f'{prefix}{timestamp}_country_dist.svg'
        plot_distribution(
            key_values=country_dist,
            path=path.join(CURRENT_DIR, f'static/{images["country_dist"]}'),
            force_range=list(country_dist)
        )
    # Generate new cumulative count and calendar plots of the year, drawn up to today while it is under way
    if daily_counts:
        end = min(date.today(), date(year, 12, 31))
        images['cumulative'] = f'{prefix}{timestamp}_cumulative.svg'
        plot_cumulative(daily_counts, year, end, path.join(CURRENT_DIR, f'static/{images["cumulative"]}'))
        images['calendar'] = f'{prefix}{timestamp}_calendar.svg'
        plot_calendar(daily_counts, year, end, path.join(CURRENT_DIR, f'static/{images["calendar"]}'))
    # Generate new scatter plot of the grades against the IMDb ratings
    if ratings:
        images['scatter'] = f'{prefix}{timestamp}_scatter.svg'
        plot_scatter(ratings, path.join(CURRENT_DIR, f'static/{images["scatter"]}'))
    return images


@app.route('/statistics', methods=['GET'])
@login_required
def statistics():

    activity = {}
    activity_metrics = ['viewing activity', 'time spent', 'average grade', 'imdb correlation']
    agg = db.session.query(func.coalesce(func.count(Title.title), 0), func.coalesce(func.sum(Title.runtime), 0),
                           func.avg(Record.grade), func.corr(Record.grade, Title.imdb_rating)) \
        .select_from(Record).join(Title) \
        .filter(Record.user_id == current_user.id)
    # This year
    this_year = agg \
        .filter(db.extract('year', Record.date) == db.extract('year', date.today())) \
        .filter(Record.include_in_recent == True) \
        .first()
    activity.update({'year': {'values': dict(zip(activity_metrics, this_year)), 'desc': 'this year'}})
    # Previous year, the count only up to the same day so that it compares with this year's
    year_expr = cast(db.extract('year', Record.date), Integer)
    previous_year = agg \
        .filter(year_expr == date.today().year - 1) \
        .filter(Record.include_in_recent == True)
    previous_activity = dict(zip(activity_metrics, previous_year.first()))
    previous_activity['viewing activity'] = previous_year \
        .filter(db.extract('doy', Record.date) <= db.extract('doy', date.today())) \
        .first()[0]
    # Overall
    start_date = db.session.query(func.min(Record.date)).filter(Record.user_id == current_user.id).scalar()
    overall_desc = f'since {start_date.strftime("%B, %Y")}' if start_date else 'overall'  # crashes if there's no "if"
    activity.update({'overall': {'values': dict(zip(activity_metrics, agg.first())), 'desc': overall_desc}})
    # Find the years of highest and lowest average grade and IMDb correlation, among those with enough movies
    yearly = db.session.query(year_expr, func.avg(Record.grade), func.corr(Record.grade, Title.imdb_rating)) \
        .select_from(Record).join(Title) \
        .filter(Record.user_id == current_user.id) \
        .filter(Record.include_in_recent == True) \
        .group_by(year_expr) \
        .having(func.count() >= MIN_YEAR_MOVIES) \
        .all()
    extremes = {}
    for i, metric in enumerate(['average grade', 'imdb correlation'], 1):
        values = [(row[0], row[i]) for row in yearly if row[i] is not None]
        if len(values) > 1:
            extremes[metric] = {'highest': max(values, key=lambda value: value[1]),
                                'lowest': min(values, key=lambda value: value[1])}

    # Year applicable = this year if today > January 31st, else last year
    year_applicable = (date.today() - timedelta(days=31)).year
    if year_applicable == date.today().year:
        total_applicable = this_year[0]
    else:
        total_applicable = Record.query \
            .filter_by(user_id=current_user.id) \
            .filter_by(include_in_recent=True) \
            .filter(db.extract('year', Record.date) == year_applicable) \
            .count()
    # Query best and worst movies from applicable year
    # Use original title for French movies if user preference is enabled
    title_expr = case(
        (and_(current_user.language == 'fr', Title.original_language == 'fr'), Title.original_title),
        else_=Title.title
    ).label('title')
    query = db.session \
        .query(Record.date, Record.tmdb_id, Record.grade,
               title_expr, db.cast(db.extract('year', Title.release_date), db.Integer).label('year'), Title.genres) \
        .select_from(Record).join(Title) \
        .filter(Record.user_id == current_user.id) \
        .filter(Record.include_in_recent == True) \
        .filter(db.extract('year', Record.date) == year_applicable)
    best = query.order_by(Record.grade.desc(), Record.insert_datetime_utc.desc()).limit(5).all()
    worst = query.order_by(Record.grade, Record.insert_datetime_utc.desc()).limit(5).all()
    # Format the results (add rank and suffix) and reorder them if needed
    best = [add_rank_and_suffix(best[i], i+1) for i in range(len(best))]
    worst = [add_rank_and_suffix(worst[i], total_applicable - i) for i in range(len(worst))]
    worst = sorted(worst, key=lambda x: x['rank'])
    # Create object to be used by Flask
    movies = [
        {'section': f'Best of {year_applicable}', 'movies': best, 'image': 'best.png'},
        {'section': f'Worst of {year_applicable}', 'movies': worst, 'image': 'worst.png'}
    ]
    tops = {}
    top_models = {
        'directors': {'role': 'director', 'nb_elements': 5},
        'actors': {'role': 'actor', 'nb_elements': 5},
        'actresses': {'role': 'actress', 'nb_elements': 5},
        'genres': {'role': 'genre', 'nb_elements': 5},
        'composers': {'role': 'composer', 'nb_elements': 3}
    }
    for top in top_models:
        values = Top.query \
            .filter_by(user_id=current_user.id) \
            .filter_by(role=top_models[top]['role']) \
            .order_by(Top.grade.desc(), Top.count.desc()) \
            .all()[:top_models[top]['nb_elements']]
        tops.update({top: values})
    # Generate a grade distribution image
    grade_dist = Record.query.filter_by(user_id=current_user.id) \
        .group_by(cast(Record.grade, Integer)) \
        .with_entities(cast(Record.grade, Integer), func.count(cast(Record.grade, Integer))) \
        .all()
    grade_dist_dict = {grade: count for grade, count in grade_dist}
    # Generate a decade distribution image
    decade_expr = cast(func.floor(func.extract('year', Title.release_date) / 10) * 10, Integer)
    decade_dist = db.session \
        .query(decade_expr, func.count()) \
        .select_from(Record).join(Title) \
        .filter(Record.user_id == current_user.id) \
        .group_by(decade_expr) \
        .all()
    decade_dist_dict = {decade: count for decade, count in decade_dist if decade is not None}

    payload = {
        'activity': activity,
        'previous_activity': previous_activity,
        'extremes': extremes,
        'tops': tops,
        'movies': movies,
        'year_applicable': year_applicable,
        'dist_images': generate_dist_images(grade_dist_dict, decade_dist_dict),
    }
    return render_template('statistics.html', payload=payload, metadata={})

@app.route('/retrospective', methods=['GET'])
@login_required
def retrospective():
    # Year applicable = this year if today > January 31st, else last year
    year_applicable = (date.today() - timedelta(days=31)).year
    # Compute totals for the applicable year and the whole previous one
    previous_year = year_applicable - 1
    activity_metrics = ['viewing activity', 'average grade', 'imdb correlation']
    year_expr = cast(db.extract('year', Record.date), Integer)
    totals = db.session.query(year_expr, func.count(Title.title), func.avg(Record.grade),
                              func.corr(Record.grade, Title.imdb_rating)) \
        .select_from(Record).join(Title) \
        .filter(Record.user_id == current_user.id) \
        .filter(year_expr.in_([previous_year, year_applicable])) \
        .filter(Record.include_in_recent == True) \
        .group_by(year_expr) \
        .all()
    totals = {year: dict(zip(activity_metrics, values)) for year, *values in totals}
    empty_totals = dict(zip(activity_metrics, [0, None, None]))
    activity = {**empty_totals, **totals.get(year_applicable, {})}
    previous_activity = {**empty_totals, **totals.get(previous_year, {})}
    # Query best and worst movies from applicable year
    # Use original title for French movies if user preference is enabled
    title_expr = case(
        (and_(current_user.language == 'fr', Title.original_language == 'fr'), Title.original_title),
        else_=Title.title
    ).label('title')
    query = db.session.query(Record.date, Record.tmdb_id, Record.grade,
            title_expr, db.cast(db.extract('year', Title.release_date), db.Integer).label('year'), Title.genres) \
        .select_from(Record).join(Title) \
        .filter(Record.user_id == current_user.id) \
        .filter(Record.include_in_recent == True) \
        .filter(db.extract('year', Record.date) == year_applicable)
    best = query.order_by(Record.grade.desc(), Record.insert_datetime_utc.desc()).limit(5).all()
    worst = query.order_by(Record.grade, Record.insert_datetime_utc.desc()).limit(5).all()
    # Format the results (add rank and suffix) and reorder them if needed
    best = [add_rank_and_suffix(best[i], i+1) for i in range(len(best))]
    worst = [add_rank_and_suffix(worst[i], activity['viewing activity'] - i) for i in range(len(worst))]
    worst = sorted(worst, key=lambda x: x['rank'])
    # Generate a grade distribution image
    grade_dist = Record.query.filter_by(user_id=current_user.id) \
        .filter_by(include_in_recent=True) \
        .filter(db.extract('year', Record.date) == year_applicable) \
        .group_by(cast(Record.grade, Integer)) \
        .with_entities(cast(Record.grade, Integer), func.count(cast(Record.grade, Integer))) \
        .all()
    grade_dist_dict = {grade: count for grade, count in grade_dist}
    # Generate a decade distribution image
    decade_expr = cast(func.floor(func.extract('year', Title.release_date) / 10) * 10, Integer)
    decade_dist = db.session \
        .query(decade_expr, func.count()) \
        .select_from(Record).join(Title) \
        .filter(Record.user_id == current_user.id) \
        .filter(Record.include_in_recent == True) \
        .filter(db.extract('year', Record.date) == year_applicable) \
        .group_by(decade_expr) \
        .all()
    decade_dist_dict = {decade: count for decade, count in decade_dist if decade is not None}
    # Generate a country distribution image of the 10 most frequent countries, a movie counting for each of its own
    origin_countries = db.session.query(Title.origin_countries) \
        .select_from(Record).join(Title) \
        .filter(Record.user_id == current_user.id) \
        .filter(Record.include_in_recent == True) \
        .filter(db.extract('year', Record.date) == year_applicable) \
        .all()
    country_dist_dict = dict(Counter(country for countries, in origin_countries for country in countries or [])
                             .most_common(10))
    # Count the movies watched each day of the applicable year and of the previous one, for the cumulative count
    # and calendar plots
    daily_counts = db.session.query(Record.date, func.count()) \
        .filter(Record.user_id == current_user.id) \
        .filter(Record.include_in_recent == True) \
        .filter(year_expr.in_([previous_year, year_applicable])) \
        .group_by(Record.date) \
        .all()
    # Pair each grade with the IMDb rating of its movie, for the scatter plot, which names the furthest ones
    ratings = db.session.query(title_expr, Title.imdb_rating, Record.grade) \
        .select_from(Record).join(Title) \
        .filter(Record.user_id == current_user.id) \
        .filter(Record.include_in_recent == True) \
        .filter(db.extract('year', Record.date) == year_applicable) \
        .filter(Title.imdb_rating != None) \
        .all()
    # Pick the month, country and decade with the most movies, shown above their charts
    favourites = {}
    month_counts = Counter()
    for day, count in daily_counts:
        if day.year == year_applicable:
            month_counts[day.month] += count
    if month_counts:
        month, count = month_counts.most_common(1)[0]
        favourites['month'] = (date(year_applicable, month, 1).strftime('%B'), count)
    # Show the country as its flag, the emoji made of the two regional indicator letters of its code
    if country_dist_dict:
        country, count = next(iter(country_dist_dict.items()))
        favourites['country'] = (''.join(chr(0x1F1E6 + ord(letter) - ord('A')) for letter in country), count)
    if decade_dist_dict:
        decade, count = max(decade_dist_dict.items(), key=lambda item: item[1])
        favourites['decade'] = (f'{decade}s', count)
    # List the posters of the year in watch order, skipping the movies without one
    posters = db.session.query(Title.id, Title.poster_path) \
        .select_from(Record).join(Title) \
        .filter(Record.user_id == current_user.id) \
        .filter(Record.include_in_recent == True) \
        .filter(db.extract('year', Record.date) == year_applicable) \
        .filter(Title.poster_path != None) \
        .order_by(Record.date, Record.insert_datetime_utc) \
        .all()
    # Lay them out in the number of columns making them biggest, on a slide about 0.6 times as wide as high
    poster_columns = max(range(1, len(posters) + 1), default=1,
                         key=lambda columns: min(0.6 / columns, 1 / 1.5 / ceil(len(posters) / columns)))
    # Create object to be used by Flask
    # Skip the best/worst sections when nothing was logged this year
    movies = [
        {'section': 'The ones that stayed with you.', 'movies': best},
        {'section': "The ones you'd rather forget.", 'movies': worst}
    ] if best else []
    payload = {
        'activity': activity,
        'previous_activity': previous_activity,
        'movies': movies,
        'year_applicable': year_applicable,
        'favourites': favourites,
        'posters': posters if len(posters) >= MIN_POSTERS else [],
        'poster_columns': poster_columns,
        'dist_images': generate_dist_images(grade_dist_dict, decade_dist_dict, country_dist_dict,
                                            dict(daily_counts), year_applicable, [tuple(row) for row in ratings]),
        'is_empty': not activity['viewing activity'],
    }
    return render_template('retrospective.html', payload=payload, metadata={})


def enrich_results(results):
    # Query (tmdb_id, grade, date) of results which were already graded by user
    records = Record.query \
        .filter(Record.user_id == current_user.id)  \
        .filter(Record.tmdb_id.in_([result['id'] for result in results])).all()
    records = dict({record.tmdb_id: record.export() for record in records})
    # Query ids of movies in user's watchlist
    watchlist_ids = get_watchlist_ids()
    # Create output dict
    output = []
    for res in results:
        output.append({
            **TitleConverter.json_to_front(res, current_user.language),
            'grade': records.get(res['id'], {}).get('grade'),
            'date': records.get(res['id'], {}).get('date'),
            'include_in_recent': records.get(res['id'], {}).get('include_in_recent', True),  # default to True
            'in_watchlist': res['id'] in watchlist_ids,
            'providers': res.get('providers', []),
        })
    return output


@app.route('/', methods=['GET', 'POST'])
@app.route('/search', methods=['GET', 'POST'])
@login_required
def search():

    if not request.args.get('query'):
        return render_template('search.html', metadata={})

    if request.method == 'POST':
        # Every form posts exactly one action key, so the branches are mutually exclusive
        if 'add_to_watchlist' in request.form:
            tmdb_id = int(get_post_result('add_to_watchlist'))
            add_to_watchlist(tmdb_id)
            flash('Movie added to watchlist', category='success')
        elif 'remove_from_watchlist' in request.form:
            tmdb_id = int(get_post_result('remove_from_watchlist'))
            remove_from_watchlist(tmdb_id)
            flash('Movie removed from watchlist', category='success')
        elif 'move_to_top_of_watchlist' in request.form:
            tmdb_id = int(get_post_result('move_to_top_of_watchlist'))
            move_to_top_of_watchlist(tmdb_id)
            flash('Moved to the top of the watchlist', category='success')
        elif 'request_on_plex' in request.form:
            request_on_plex(int(get_post_result('request_on_plex')))

    query = request.args['query']
    nb_results = int(request.args.get('nb_results', 10))
    plex_lookup = start_plex_lookup()
    result_ids = title_collector.tmdb.search(query)
    payload = enrich_results(title_collector.collect_bulk(result_ids[:nb_results]))
    # Add Plex to the providers of the movies available there, and flag the ones with a pending request
    plex_statuses = plex_lookup.result() if plex_lookup else {}
    for title in payload:
        plex_status = plex_statuses.get(title['id'], -1)
        if plex_status == 5:
            title['providers'].append('plex')
        title['plex_request_pending'] = 1 <= plex_status <= 4
    metadata = {
        'query': query,
        'scroll_to': int(float(request.args.get('scroll_to', 0))),
        'show_more_button': nb_results < len(result_ids),
        'providers': current_user.providers,
        'overseerr_available': overseerr.is_available,
    }
    return render_template('search.html', payload=payload, metadata=metadata)


def get_watchlist_ids():
    ids = WatchlistItem.query \
        .with_entities(WatchlistItem.tmdb_id) \
        .filter(WatchlistItem.user_id == current_user.id) \
        .all()
    return [_id for _id, in ids]


def get_plex_status(tmdb_id):
    # Get the status of the movie on Overseerr: 2 to 4 once requested, 5 once available on Plex, else 1 or -1. Only
    # for the accounts allowed on Plex: the others have no use for it, and each lookup costs a call
    if not current_user.plex_allowed or not overseerr.is_available:
        return -1
    return overseerr.request_status(tmdb_id)


def start_plex_lookup():
    # Start listing the status of the movies on Plex in the background, so that it runs while the page waits for
    # TMDb. Only for the accounts allowed on Plex that show it
    if not current_user.plex_allowed or 'plex' not in current_user.providers or not overseerr.is_available:
        return None
    return plex_executor.submit(overseerr.movie_statuses)


def request_on_plex(tmdb_id):
    # Check the right here, not only in the templates: a hidden button does not stop a POST made by hand
    if not current_user.plex_allowed:
        flash('Plex is not available for your account', category='error')
    elif overseerr.is_available:
        overseerr.request_title(tmdb_id)
        flash('Movie requested on Plex', category='success')
    else:
        flash('Plex requests are unavailable for now', category='error')


def get_providers(tmdb_id, plex_status=None):
    # Get the streaming providers from TMDb, plus Plex if the movie is available there. The status on Plex is
    # looked up, unless the caller already has it
    providers = title_collector.tmdb.providers(tmdb_id)
    if plex_status is None:
        plex_status = get_plex_status(tmdb_id)
    if plex_status == 5:
        providers.append('plex')
    return providers


def add_to_watchlist(tmdb_id):
    title = title_collector.collect(tmdb_id)
    upsert_title_metadata(title)
    providers = get_providers(tmdb_id)
    item = WatchlistItem(user_id=current_user.id, tmdb_id=tmdb_id, providers=providers)
    db.session.add(item)
    db.session.commit()


def remove_from_watchlist(tmdb_id):
    to_delete = WatchlistItem.query.filter_by(tmdb_id=tmdb_id, user_id=current_user.id).all()
    for record in to_delete:
        db.session.delete(record)
    db.session.commit()


def move_to_top_of_watchlist(tmdb_id):
    items = WatchlistItem.query.filter_by(tmdb_id=tmdb_id, user_id=current_user.id).all()
    for item in items:
        item.moved_to_top_datetime_utc = utcnow()
        item.update_datetime_utc = utcnow()
    db.session.commit()


@app.route('/watchlist', methods=['GET', 'POST'])
@login_required
def watchlist():

    if request.method == 'POST':
        # Every form posts exactly one action key, so the branches are mutually exclusive
        if 'remove_from_watchlist' in request.form:
            tmdb_id = int(get_post_result('remove_from_watchlist'))
            remove_from_watchlist(tmdb_id)
            flash('Movie removed from watchlist', category='success')
        elif 'request_on_plex' in request.form:
            request_on_plex(int(get_post_result('request_on_plex')))
        elif 'move_to_top_of_watchlist' in request.form:
            tmdb_id = int(get_post_result('move_to_top_of_watchlist'))
            move_to_top_of_watchlist(tmdb_id)
            flash('Moved to the top of the watchlist', category='success')

    query = db.session \
        .query(WatchlistItem, Title) \
        .select_from(WatchlistItem).join(Title) \
        .filter(WatchlistItem.user_id == current_user.id) \
        .order_by(func.coalesce(WatchlistItem.moved_to_top_datetime_utc, WatchlistItem.insert_datetime_utc).desc())

    request_statuses = overseerr.request_statuses() if current_user.plex_allowed and overseerr.is_available else {}
    payload = [(watchlist_item.export(), title.export(current_user.language)) for watchlist_item, title in query.all()]
    # If the user has plex, the movie is not yet tagged as available on plex in the watchlist, but the user requested
    # it and the request was completed, then add "plex" to the providers
    if 'plex' in current_user.providers:
        for watchlist_item, _ in payload:
            if 'plex' not in watchlist_item['providers']:
                if request_statuses.get(watchlist_item['tmdb_id'], -1) == 5:
                    watchlist_item['providers'].append('plex')
    metadata = {
        'scroll_to': int(float(request.args.get('scroll_to', 0))),
        'filters': request.args.get('providers').split(',') if request.args.get('providers') else [],
        'providers': current_user.providers,
        'request_statuses': request_statuses,
        'overseerr_available': overseerr.is_available,
    }
    return render_template('watchlist.html', payload=payload, metadata=metadata)


def refresh_materialized_views():
    # Generate SQL request
    with open(path.join(CURRENT_DIR, 'queries/refresh_materialized_views.sql')) as f:
        sql = f.read()
    # Asynchronous execution of materialized views refresh
    async_execute_text(sql)


@app.route('/movie/<tmdb_id>', methods=['GET', 'POST'])
@login_required
def movie(tmdb_id):

    # Get movie item
    tmdb_id = int(tmdb_id)
    _title = title_collector.collect(tmdb_id)
    title = enrich_results([_title])[0]

    if request.method == 'POST':

        # Every form posts exactly one action key, so the branches are mutually exclusive
        if 'add_to_watchlist' in request.form:
            add_to_watchlist(tmdb_id)
            flash('Movie added to watchlist', category='success')
        elif 'remove_from_watchlist' in request.form:
            remove_from_watchlist(tmdb_id)
            flash('Movie removed from watchlist', category='success')
        elif 'move_to_top_of_watchlist' in request.form:
            move_to_top_of_watchlist(tmdb_id)
            flash('Moved to the top of the watchlist', category='success')
        elif 'request_on_plex' in request.form:
            request_on_plex(tmdb_id)

        elif 'remove' in request.form:
            # Delete the movie from the database
            to_delete = Record.query.filter_by(user_id=current_user.id, tmdb_id=tmdb_id).all()
            for record in to_delete:
                db.session.delete(record)
            db.session.commit()
            flash('Movie successfully removed', category='success')
            # Update title element
            title.pop('grade')
            title.pop('date')
            # Start statistics refresh
            refresh_materialized_views()

        elif 'gradeRange' in request.form:
            # Get submitted grade
            grade = float(get_post_result('gradeRange'))
            # Get the watch date: a movie watched long ago stays out of Recent, with the date it was added
            watched = request.form['watched']
            include_in_recent = watched != 'long'
            if watched == 'date':
                watched_date = min(date.fromisoformat(request.form['watched_date']), date.today())
            elif watched == 'yesterday':
                watched_date = date.today() - timedelta(days=1)
            else:
                watched_date = date.today()
            # If there is already a grade, then it's an update. Otherwise it's an addition
            if title.get('grade') is not None:
                action = 'updated'
                # Update the movie in the records table, keeping the date of a movie watched long ago
                values = {'grade': grade, 'include_in_recent': include_in_recent, 'update_datetime_utc': utcnow()}
                if include_in_recent:
                    values['date'] = title['date'] = watched_date
                Record.query \
                    .filter_by(user_id=current_user.id, tmdb_id=tmdb_id) \
                    .update(values)
            else:
                action = 'added'
                # Add the movie to the titles table
                upsert_title_metadata(_title)
                # Add the movie to the records table, with when it was added to the watchlist (if in it)
                item = db.session.get(WatchlistItem, (current_user.id, tmdb_id))
                record = Record(current_user.id, tmdb_id, grade, date=watched_date, include_in_recent=include_in_recent,
                                watchlisted_datetime_utc=item.insert_datetime_utc if item else None)
                db.session.add(record)
                # Remove from watchlist (if in it)
                remove_from_watchlist(tmdb_id)
                # Update the title element
                title['date'] = watched_date
            # Commit add/update changes
            db.session.commit()
            flash(f'Movie successfully {action}', category='success')
            # Update title element
            title['grade'] = grade
            title['include_in_recent'] = include_in_recent
            # Start statistics refresh
            refresh_materialized_views()

    # Get the streaming providers and the status on Plex, once any request on Plex was made
    plex_status = get_plex_status(tmdb_id)
    title['providers'] = get_providers(tmdb_id, plex_status)
    metadata = {
        'providers': current_user.providers,
        'overseerr_available': overseerr.is_available,
        'plex_request_pending': 2 <= plex_status <= 4,
    }

    if request.method == 'GET' and request.args.get('show_slider', False):
        # Preselect the watch date of the record, if any
        today = date.today()
        if title.get('grade') is None:
            watched = 'today'
        elif not title['include_in_recent']:
            watched = 'long'
        elif title['date'] == today:
            watched = 'today'
        elif title['date'] == today - timedelta(days=1):
            watched = 'yesterday'
        else:
            watched = 'date'
        metadata.update({
            'mode': 'show_slider',
            'grade_as_int': current_user.grade_as_int,
            'watched': watched,
            'today': today,
        })
        return render_template('movie.html', payload=title, metadata=metadata)

    # Prepare page and title metadata
    title['in_watchlist'] = tmdb_id in get_watchlist_ids()
    metadata.update({
        'mode': 'show_edit_buttons' if title.get('grade') is not None else 'show_add_buttons',
    })
    return render_template('movie.html', payload=title, metadata=metadata)


@app.route('/people', methods=['GET', 'POST'])
@login_required
def people():

    if not request.args.get('person_id') and not request.args.get('query'):
        # Return empty people search page
        return render_template('people.html', payload={}, metadata={})

    elif request.args.get('query'):
        metadata = {'query': request.args.get('query')}
        # Clean people query
        query = request.args.get('query')
        clean_query = "&".join([word for word in re.sub(r"[\W]", " ", query).split(" ") if len(word) > 0])
        # Generate SQL request
        with open(path.join(CURRENT_DIR, 'queries/people_search_by_name.sql')) as f:
            sql = f.read().format(query=clean_query, user_id=current_user.id)

    else:
        # Cast to int: the query is built by .format(), so it must never see raw request input
        person_id = int(request.args.get('person_id'))
        metadata = {'person_id': person_id}
        # Generate SQL request
        with open(path.join(CURRENT_DIR, 'queries/people_search_by_id.sql')) as f:
            sql = f.read().format(person_id=person_id, user_id=current_user.id)

    # Execute SQL request
    response = execute_text(sql)
    # Parse query response
    payload = {'titles': [], 'person': {'roles': {}}}
    for i, row in enumerate(response):
        if i == 0:
            person = Person.query.filter_by(id=row._mapping['person_id']).first()
            payload['person']['name'] = person.name
            if person.profile_path:
                payload['person']['image'] = 'https://image.tmdb.org/t/p/w185' + person.profile_path
                payload['person']['fullscreen_image'] = 'https://image.tmdb.org/t/p/w780' + person.profile_path
        title = {k: v for k, v in zip(response._metadata.keys, row)}
        for role in title['roles']:
            payload['person']['roles'][role] = payload['person']['roles'].get(role, 0) + 1
        payload['titles'].append(title)

    return render_template('people.html', payload=payload, metadata=metadata)


@app.route('/settings', methods=['GET', 'POST'])
@login_required
def settings():

    available_providers = {
        'netflix': 'Netflix',
        'amazonprimevideo': 'Amazon Prime Video',
        'canal': 'Canal+',
        'disneyplus': 'Disney+',
        'mubi': 'Mubi',
        'universcine': 'Univers Ciné',
        'arte': 'Arte',
        'appletv': 'Apple TV',
    }
    # Plex is offered only to the accounts allowed on it: the users_plex_only_if_allowed constraint refuses it in the
    # providers of the others
    if current_user.plex_allowed:
        available_providers['plex'] = 'Plex'
    user_providers = {provider: provider in current_user.providers for provider in available_providers.keys()}

    if request.method == 'GET':
        decimal_grades = not current_user.grade_as_int
        original_titles_fr = current_user.language == 'fr'

    elif request.method == 'POST':
        modified = False
        # If decimal_grades preference was changed, change it in the db
        decimal_grades = 'decimal_grades' in request.form
        if decimal_grades == current_user.grade_as_int:
            current_user.grade_as_int = not decimal_grades
            modified = True
        # If original_titles_fr preference was changed, change it in the db
        original_titles_fr = 'original_titles_fr' in request.form
        if original_titles_fr != (current_user.language == 'fr'):
            current_user.language = 'fr' if original_titles_fr else 'en'
            modified = True
            refresh_materialized_views()
        # If the list of providers was changed, change it in the db
        submitted_providers = {provider: provider in request.form for provider in available_providers}
        if submitted_providers != user_providers:
            current_user.providers = [k for k, v in submitted_providers.items() if v]
            user_providers = submitted_providers
            modified = True
        # Apply changes if any
        if modified:
            current_user.update_datetime_utc = utcnow()
            db.session.commit()
            flash('Settings were successfully updated', category='success')
        else:
            flash('No settings were changed', category='error')

    # Make a new invitation link on each visit, valid for a week from then
    invite_url = url_for('signup', invite=invite_serializer.dumps(current_user.id)) if current_user.can_invite else None

    payload = {
        'decimal_grades': decimal_grades,
        'original_titles_fr': original_titles_fr,
        'providers': user_providers,
        'provider_names': available_providers,
        'invite_url': invite_url,
    }

    return render_template('settings.html', payload=payload, metadata={})


# Keep the form of dates the user last tapped to, posted by dates.js
@app.route('/settings/dates', methods=['POST'])
@login_required
def settings_dates():
    current_user.absolute_dates = request.form['absolute_dates'] == 'true'
    current_user.update_datetime_utc = utcnow()
    db.session.commit()
    return '', 204


def enrich_titles(title_ids):
    # Fetch data on required titles, keep ID as key, so you can order them later
    titles = {title.id: title for title in Title.query.filter(Title.id.in_(title_ids)).all()}
    # Query ids of movies in user's watchlist
    watchlist_ids = get_watchlist_ids()
    # Create output dict
    output = []
    for title_id in title_ids:
        output.append({
            **titles[title_id].export(language=current_user.language),
            'in_watchlist': title_id in watchlist_ids,
        })
    return output


@app.route('/recos', methods=['GET', 'POST'])
@login_required
def recos():

    if request.method == 'POST':
        # Every form posts exactly one action key, so the branches are mutually exclusive
        if 'add_to_watchlist' in request.form:
            tmdb_id = int(get_post_result('add_to_watchlist'))
            add_to_watchlist(tmdb_id)
            flash('Movie added to watchlist', category='success')
        elif 'remove_from_watchlist' in request.form:
            tmdb_id = int(get_post_result('remove_from_watchlist'))
            remove_from_watchlist(tmdb_id)
            flash('Movie removed from watchlist', category='success')
        elif 'blacklist' in request.form:
            tmdb_id = int(get_post_result('blacklist'))
            item = BlacklistItem(current_user.id, tmdb_id)
            db.session.add(item)
            db.session.commit()
            flash('Movie hidden from recos', category='success')

    # Generate SQL request
    with open(path.join(CURRENT_DIR, 'queries/recommended_movies.sql')) as f:
        sql = f.read().format(user_id=current_user.id)
    # Execute SQL request and parse response
    response = execute_text(sql)
    title_ids = [title_id for title_id, in response]

    # Check whether we need to display "More" button
    nb_results = min(int(request.args.get('nb_results', 5)), MAX_RECOS)
    show_more_button = nb_results < min(len(title_ids), MAX_RECOS)

    # Check providers of the results
    titles_enriched = enrich_titles(title_ids)[:nb_results]
    for title in titles_enriched:
        title['providers'] = get_providers(title['id'])

    # Prepare payload and metadata
    payload = {'titles': titles_enriched}
    metadata = {
        'scroll_to': int(float(request.args.get('scroll_to', 0))),
        'show_more_button': show_more_button,
        'providers': current_user.providers,
    }

    return render_template('recos.html', payload=payload, metadata=metadata)


@app.route('/library', methods=['GET'])
@login_required
def library():
    # COLLECT RECORDS
    records = db.session \
        .query(Record, Title) \
        .select_from(Record).join(Title) \
        .filter(Record.user_id == current_user.id)

    # FILTER RECORDS
    filter_genre = request.args.get('filter_genre') or None
    if filter_genre is not None:
        records = records.filter(Title.genres.any_() == filter_genre)
    filter_country = request.args.get('filter_country') or None
    if filter_country is not None:
        records = records.filter(Title.origin_countries.any_() == filter_country)
    year_expr = cast(db.extract('year', Record.date), Integer)
    filter_year = request.args.get('filter_year', type=int)
    if filter_year is not None:
        records = records.filter(year_expr == filter_year, Record.include_in_recent == True)

    # LIST THE YEARS OF THE USER'S DATED RECORDS
    years = db.session \
        .query(year_expr) \
        .filter(Record.user_id == current_user.id, Record.include_in_recent == True) \
        .distinct() \
        .order_by(year_expr.desc())

    # LIST THE USER'S 20 MOST WATCHED COUNTRIES (THE PAGE NAMES AND SORTS THEM)
    countries = db.session \
        .query(func.unnest(Title.origin_countries).label('country')) \
        .select_from(Record).join(Title) \
        .filter(Record.user_id == current_user.id) \
        .subquery()
    top_countries = db.session \
        .query(countries.c.country) \
        .group_by(countries.c.country) \
        .order_by(func.count().desc(), countries.c.country) \
        .limit(20)

    # ORDER RECORDS
    sort_by = request.args.get('sort_by', 'grade_desc')
    if sort_by == 'grade_asc':
        sort_by_obj = Record.grade.asc()
    elif sort_by == 'imdb_rating_desc':
        sort_by_obj = func.coalesce(Title.imdb_rating, 0).desc()
    elif sort_by == 'imdb_rating_asc':
        sort_by_obj = Title.imdb_rating.asc()
    elif sort_by == 'date_added_desc':
        sort_by_obj = Record.date.desc()
    elif sort_by == 'date_added_asc':
        sort_by_obj = Record.date.asc()
    else:
        sort_by_obj = Record.grade.desc()
    records = records.order_by(sort_by_obj, Record.insert_datetime_utc.desc())

    # COUNT RECORDS AND LIMIT RESULTS
    nb_records = records.count()
    nb_results = int(request.args.get('nb_results', 40))
    records = records.limit(nb_results)

    # RETURN PAYLOAD AND METADATA
    payload = [(record.export(), title.export(current_user.language)) for record, title in records.all()]
    show_more_button = nb_records > len(payload)
    metadata = {
        'scroll_to': int(float(request.args.get('scroll_to', 0))),
        'sort_by': sort_by,
        'submenu': request.args.get('submenu', 'inactive'),
        'filter_genre': filter_genre,
        'genres': Tmdb.GENRES,
        'filter_country': filter_country,
        'countries': [country for country, in top_countries],
        'filter_year': filter_year,
        'years': [year for year, in years],
        'show_more_button': show_more_button,
    }
    return render_template('library.html', payload=payload, metadata=metadata)
