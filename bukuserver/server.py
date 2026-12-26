#!/usr/bin/env python
# pylint: disable=wrong-import-order, ungrouped-imports
"""Server module."""
import os
import sys
import importlib.metadata
from enum import Enum
from typing import Optional, TypeVar
from urllib.parse import urlsplit, urlunsplit, parse_qs

import click
import flask
from flask import Flask, redirect, request, url_for
from flask.cli import FlaskGroup
from flask_admin import Admin
from flask_admin.theme import Bootstrap4Theme
from flasgger import Swagger

from buku import __version__

try:
    from .middleware import ReverseProxyPrefixFix
except ImportError:
    from bukuserver.middleware import ReverseProxyPrefixFix

try:
    from . import api, views, util, _p, _l, gettext, ngettext, DB
    from .util import DbSwitchMode, UrlRenderMode
except ImportError:
    from bukuserver import api, views, util, _p, _l, gettext, ngettext, DB
    from bukuserver.util import DbSwitchMode, UrlRenderMode

FLASK_VERSION = importlib.metadata.version('flask')


_BOOL_VALUES = {'true': True, '1': True, 'false': False, '0': False}
def get_bool_from_env_var(key: str, default_value: bool = False) -> bool:
    """Get bool value from env var."""
    return _BOOL_VALUES.get((os.getenv(key) or '').lower(), default_value)

E = TypeVar('E', bound=Enum)
def get_enum_from_env_var(key: str, enum: E, default_value: Optional[E] = None) -> E:
    try:
        return enum[(os.getenv(key) or '').upper().replace('-', '_')]
    except KeyError:
        return default_value


def init_locale(app, context_processor=lambda: {}):
    try:
        from flask_babel import Babel
        Babel().init_app(app, locale_selector=lambda: app.config['BUKUSERVER_LOCALE'])
        app.context_processor(lambda: {'lang': app.config['BUKUSERVER_LOCALE'] or 'en', **context_processor()})
    except Exception as e:
        app.jinja_env.add_extension('jinja2.ext.i18n')
        app.jinja_env.install_gettext_callables(gettext, ngettext, newstyle=True)
        app.logger.warning(f'failed to init locale ({e})')
        app.context_processor(lambda: {'lang': '', **context_processor()})


# handling popup= URL argument
def before_request():
    _post_popup = request.headers.get('Content-Type') != 'application/json' and request.form.get('popup')
    flask.g.popup = request.args.get('popup') or _post_popup
    mode = flask.current_app.config.get('BUKUSERVER_DB_FILE_SWITCH', views.DEFAULT_DB_SWITCH_MODE)
    if mode is not DbSwitchMode.DISABLED and not request.path.startswith('/api/') and request.args.get('db'):
        api.ApiCurrentDbView.switch_db(request.args.get('db'), mode=mode)
    # Read-only mode already disables admin create/edit/delete. Apply the same
    # restriction to mutating API calls. fetch_data and network_handle are POST
    # endpoints that only look up remote metadata, so they stay available.
    if (
        flask.current_app.config.get('BUKUSERVER_READONLY')
        and request.path.startswith('/api/')
        and request.method not in ('GET', 'HEAD', 'OPTIONS')
        and request.path not in ('/api/fetch_data', '/api/network_handle')
    ):
        return flask.jsonify(status=1, message='Server is read-only.'), 403

# applying popup= to the redirect URL
def after_request(response):
    if flask.g.popup and 'Location' in response.headers:
        _scheme, _netloc, _path, _query, _fragment = urlsplit(response.headers['Location'])
        _params = parse_qs(_query)
        if not _params.get('popup'):
            _query = '&'.join(s for s in [_query, 'popup=True'] if s)
            response.headers['Location'] = urlunsplit((_scheme, _netloc, _path, _query, _fragment))
    return response


def create_app(db_file=None):
    """create app."""
    app = Flask(__name__)
    db_file = DB.path(os.getenv('BUKUSERVER_DB_FILE') or db_file)
    os.environ.setdefault('FLASK_DEBUG', ('1' if get_bool_from_env_var('BUKUSERVER_DEBUG') else '0'))
    per_page = int(os.getenv('BUKUSERVER_PER_PAGE', str(views.DEFAULT_PER_PAGE)))
    per_page = per_page if per_page > 0 else views.DEFAULT_PER_PAGE
    app.config['BUKUSERVER_PER_PAGE'] = per_page
    db_switch_mode = get_enum_from_env_var('BUKUSERVER_DB_FILE_SWITCH', DbSwitchMode, views.DEFAULT_DB_SWITCH_MODE)
    app.config['BUKUSERVER_DB_FILE_SWITCH'] = db_switch_mode
    app.config['BUKUSERVER_URL_RENDER_MODE'] = \
        get_enum_from_env_var('BUKUSERVER_URL_RENDER_MODE', UrlRenderMode, views.DEFAULT_URL_RENDER_MODE)
    app.config['SECRET_KEY'] = os.getenv('BUKUSERVER_SECRET_KEY') or os.urandom(24)
    app.config['BUKUSERVER_READONLY'] = \
        get_bool_from_env_var('BUKUSERVER_READONLY')
    app.config['BUKUSERVER_DISABLE_FAVICON'] = \
        get_bool_from_env_var('BUKUSERVER_DISABLE_FAVICON', True)
    app.config['BUKUSERVER_OPEN_IN_NEW_TAB'] = \
        get_bool_from_env_var('BUKUSERVER_OPEN_IN_NEW_TAB')
    app.config['BUKUSERVER_AUTOFETCH'] = \
        get_bool_from_env_var('BUKUSERVER_AUTOFETCH', True)
    app.config['BUKUSERVER_FETCH_BY_IP'] = \
        get_bool_from_env_var('BUKUSERVER_FETCH_BY_IP', False)
    app.config['BUKUSERVER_DB_FILE'] = db_file
    # Mitigate Host header poisoning: when set, url_for(..., _external=True) uses
    # this instead of the client-supplied Host header. Recommended for production
    # and when behind a reverse proxy (e.g. BUKUSERVER_SERVER_NAME=example.com:443).
    server_name = os.getenv('BUKUSERVER_SERVER_NAME')
    if server_name:
        app.config['SERVER_NAME'] = server_name
    reverse_proxy_path = os.getenv('BUKUSERVER_REVERSE_PROXY_PATH')
    if reverse_proxy_path:
        if not reverse_proxy_path.startswith('/'):
            print('Warning: reverse proxy path should include preceding slash')
        if reverse_proxy_path.endswith('/'):
            print('Warning: reverse proxy path should not include trailing slash')
        app.config['REVERSE_PROXY_PATH'] = reverse_proxy_path
        ReverseProxyPrefixFix(app)
    theme = (os.getenv('BUKUSERVER_THEME') or 'default').lower()
    app.config['BUKUSERVER_LOCALE'] = os.getenv('BUKUSERVER_LOCALE') or 'en'
    _dir = os.path.dirname(os.path.realpath(__file__))
    app.config['SWAGGER'] = {'title': 'Bukuserver API', 'doc_dir': os.path.join(_dir, 'apidocs')}
    app.app_context().push()
    DB.init(db_file)
    init_locale(app)
    app.before_request(before_request)
    app.after_request(after_request)

    @app.shell_context_processor
    def shell_context():
        """Shell context definition."""
        return {'app': app, 'bukudb': DB.bukudb}

    app.jinja_env.globals.update(_p=_p, DB_SWITCH=db_switch_mode is not DbSwitchMode.DISABLED)
    app.jinja_env.filters.update(util.JINJA_FILTERS)

    admin = Admin(
        app, name='buku server', theme=Bootstrap4Theme(swatch=theme),
        index_view=views.CustomAdminIndexView(
            template='bukuserver/home.html', url='/'
        )
    )
    Swagger(app, template_file=os.path.join(_dir, 'apidocs', 'template.yml'))
    # routing
    #  api
    app.add_url_rule('/api/tags', 'get_all_tags', api.get_all_tags, methods=['GET'], strict_slashes=False)
    app.add_url_rule('/api/tags/<tag>', view_func=api.ApiTagView.as_view('tag'), methods=['GET', 'PUT', 'DELETE'])
    app.add_url_rule('/api/bookmarks', view_func=api.ApiBookmarksView.as_view('bookmarks'), methods=['GET', 'POST', 'DELETE'])
    app.add_url_rule('/api/bookmarks/<int:index>', view_func=api.ApiBookmarkView.as_view('bookmark'), methods=['GET', 'PUT', 'DELETE'])
    app.add_url_rule('/api/bookmarks/refresh', 'bookmarks_refresh', api.refresh_bookmark, defaults={'index': None}, methods=['POST'])
    app.add_url_rule('/api/bookmarks/reorder', 'bookmarks_reorder', api.reorder_bookmarks, methods=['POST'])
    app.add_url_rule('/api/bookmarks/<int:index>/refresh', 'bookmark_refresh', api.refresh_bookmark, methods=['POST'])
    app.add_url_rule('/api/bookmarks/<int:index>/tiny', 'tiny_url', api.get_tiny_url, methods=['GET'])
    app.add_url_rule('/api/bookmarks/<int:start_index>/<int:end_index>',
                     view_func=api.ApiBookmarkRangeView.as_view('bookmark_range'), methods=['GET', 'PUT', 'DELETE'])
    app.add_url_rule('/api/bookmarks/search', view_func=api.ApiBookmarkSearchView.as_view('bookmarks_search'), methods=['GET', 'DELETE'])
    if db_switch_mode is not DbSwitchMode.DISABLED:
        app.add_url_rule('/api/current_db', view_func=api.ApiCurrentDbView.as_view('current_db'), methods=['GET', 'POST'])
    app.add_url_rule('/api/network_handle', 'network_handle', api.handle_network, methods=['POST'])
    app.add_url_rule('/api/fetch_data', 'fetch_data', api.fetch_data, methods=['POST'])

    #  non api
    @app.route('/favicon.ico')
    def favicon():
        return redirect(url_for('static', filename='bukuserver/favicon.svg'), code=301)  # permanent redirect

    app.add_url_rule('/bookmarklet', 'bookmarklet', api.bookmarklet_redirect, methods=['GET'])
    admin.add_view(views.BookmarkModelView(_l('Bookmarks')))
    admin.add_view(views.TagModelView(_l('Tags')))
    admin.add_view(views.StatisticView(_l('Statistic'), endpoint='statistic'))
    return app


class CustomFlaskGroup(FlaskGroup):  # pylint: disable=too-few-public-methods
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        for idx, param in enumerate(self.params):
            if param.name == "version":
                self.params[idx].help = "Show the program version"
                self.params[idx].callback = get_custom_version


def get_custom_version(ctx, param, value):
    if not value or ctx.resilient_parsing:
        return
    message = "\n".join(["%(app_name)s %(app_version)s", "Flask %(version)s", "Python %(python_version)s"])
    click.echo(
        message
        % {
            "app_name": "buku",
            "app_version": __version__,
            "version": FLASK_VERSION,
            "python_version": sys.version,
        },
        color=ctx.color,
    )
    ctx.exit()


@click.group(cls=CustomFlaskGroup, create_app=create_app)
def cli():
    """This is a script for the bukuserver application."""


if __name__ == '__main__':
    cli()
