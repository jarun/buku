"""test module."""
import json
import logging
import os
import signal
import sys
import unittest
from itertools import product
from textwrap import dedent
from configparser import ConfigParser
from unittest import mock
from urllib.parse import urlparse

import pytest

from buku import DELIM, FIELD_FILTER, ALL_FIELDS, SortKey, FetchResult, DbFile, is_int, prep_tag_search, \
                 print_rec_with_filter, get_netloc, extract_auth, parse_range, split_by_marker, dbs_list


def check_import_html_results_contains(result, expected_result):
    count = 0
    for r in result:
        for idx, exp_r in enumerate(expected_result):
            if r == exp_r:
                count += idx
    n = len(expected_result) - 1
    return count == n * (n + 1) / 2


@pytest.mark.parametrize('url, result', [
    ('http://user:password@hostname:1234/path?query#hash', 'user:password'),
    ('http://:password@hostname:1234/path?query#hash', ':password'),
    ('http://user:@hostname:1234/path?query#hash', 'user:'),
    ('http://user@hostname:1234/path?query#hash', 'user'),
    ('http://@hostname:1234/path?query#hash', ''),
    ('http://hostname:1234/path?query#hash', None),
    ('//[', ValueError('Invalid IPv6 URL')),
    ('//⁈', ValueError("netloc '⁈' contains invalid characters under NFKC normalization")),
])
def test_extract_auth(url, result):
    if not isinstance(result, Exception):
        assert extract_auth(url) == (result, 'http://hostname:1234/path?query#hash')
    else:
        try:
            extract_auth(url)
        except Exception as e:
            assert repr(e) == repr(result)
        else:
            assert False, f'expected {repr(result)} to be raised'


@pytest.mark.parametrize('url, netloc', [
    ['http://example.com', 'example.com'],
    ['example.com/#foo/bar', 'example.com'],
    ['ftp://ftp.somedomain.org', 'ftp.somedomain.org'],
    ['about:newtab', None],
    ['chrome://version/', 'version'],
    ['javascript:void(0.0)', None],
    ['data:,text.with.dots', None],
    ['http://[', None],  # parsing error
    ['http://⁈', None],  # parsing error
])
def test_get_netloc(url, netloc):
    assert get_netloc(url) == netloc


@pytest.mark.parametrize('url, exp_res', [
    ['http://example.com', False],
    ['example.com/#foo/bar', False],
    ['example.com:80/#foo/bar', False],
    ['ftp://ftp.somedomain.org', False],
    ['http://examplecom.', True],   # ends with a '.'
    ['http://examplecom.:80', True],   # ends with a '.'
    ['http://.example.com', True],  # starts with a '.'
    ['http://example.com.', True],  # ends with a '.'
    ['http://example.com.:80', True],  # ends with a '.'
    ['about:newtab', True],
    ['chrome://version/', True],    # contains no '.'
    ['javascript:void(0.0)', True],
    ['data:,text.with.dots', True],
    ['http://[', True],             # parsing error
    ['http://⁈', True],             # parsing error
])
def test_is_bad_url(url, exp_res):
    import buku

    res, res_noip = (buku.is_bad_url(url, permit_ip=x) for x in [True, False])
    assert res == exp_res
    assert res_noip == exp_res

@pytest.mark.parametrize('permit_ip', [True, False])
@pytest.mark.parametrize('ip_url', ['127.0.0.1', 'http://127.0.0.1:80', 'http://127.0.0.1:5000/bookmark/'])
def test_is_bad_url_permit_ip(ip_url, permit_ip):
    import buku

    res = buku.is_bad_url(ip_url, permit_ip=permit_ip)
    assert res == (not permit_ip)


@pytest.mark.parametrize(
    "url, exp_res",
    [
        ("http://example.com/file.pdf", True),
        ("http://example.com/file.txt", True),
        ("http://example.com/file.jpg", False),
    ],
)
def test_is_ignored_mime(url, exp_res):
    """test func."""
    import buku

    assert exp_res == buku.is_ignored_mime(url)


def test_gen_headers():
    """test func."""
    import buku

    exp_myheaders = {
        'Accept-Encoding': 'gzip,deflate',
        'User-Agent': buku.USER_AGENT,
        'Sec-Fetch-Mode': 'navigate',
        'Accept': '*/*',
        'Cookie': '',
        'DNT': '1',
    }
    buku.gen_headers()
    assert buku.MYPROXY is None
    assert buku.MYHEADERS == exp_myheaders


@pytest.mark.parametrize("m_myproxy", [None, mock.Mock()])
def test_get_PoolManager(m_myproxy):
    """test func."""
    with mock.patch("buku.urllib3"):
        import buku

        buku.myproxy = m_myproxy
        assert buku.get_PoolManager()


@pytest.mark.parametrize(
    "keywords, exp_res",
    [
        ([""], DELIM),
        ([","], DELIM),
        (["tag1, tag2"], ",tag1,tag2,"),
        ([" a tag , ,   ,  ,\t,\n,\r,\x0b,\x0c"], ",a tag,"),  # whitespaces
        ([",,,,,"], ","),  # empty tags
        (["\"tag\",'tag',tag"], ",\"tag\",'tag',tag,"),  # escaping quotes
        (["tag,tag, tag,  tag,tag , tag "], ",tag,"),  # duplicates, excessive spaces
        (["tag1", "tag2", "tag3"], ",tag1 tag2 tag3,"),
        (["tag1", "tag2"], ",tag1 tag2,"),
        (["tag1"], ",tag1,"),
        (["tag1,tag2", "tag3"], ",tag1,tag2 tag3,"),
        (["tag1,tag2", "tag3,tag4"], ",tag1,tag2 tag3,tag4,"),
        (["tag1,tag2"], ",tag1,tag2,"),
        (["z_tag,a_tag,n_tag"], ",a_tag,n_tag,z_tag,"),  # sorting tags
        (["  "], ","),
        ([""], ","),
        ([","], ","),
        ([], ","),  # call with empty list
        ([None], ","),
        (None, None),  # call with None
        # combo
        (
            [',,z_tag, a tag ,\t,,,  ,n_tag ,n_tag, a_tag, \na tag  ,\r, "a_tag"'],
            ',"a_tag",a tag,a_tag,n_tag,z_tag,',
        ),
    ],
)
@pytest.mark.parametrize('prefix', [None, '', '+', '-'])
def test_parse_tags(prefix, keywords, exp_res):
    """test func."""
    import buku

    edit_input = prefix is not None
    if keywords is None:
        assert buku.parse_tags(keywords, edit_input=edit_input) is None
    else:
        _keywords = ([] if not prefix else [prefix]) + keywords
        assert buku.parse_tags(_keywords, edit_input=edit_input) == (prefix or '') + exp_res


def test_parse_tags_no_args():
    import buku

    assert buku.parse_tags() == DELIM


@pytest.mark.parametrize("field_filter, exp_res", [
    (0, ["1. title1\n   > http://url1.com\n   + desc1\n   # tag1\n",
         "2. title2\n   > http://url2.com\n   + desc2\n   # tag1,tag2\n"]),
    (1, ["1\thttp://url1.com", "2\thttp://url2.com"]),
    (2, ["1\thttp://url1.com\ttag1", "2\thttp://url2.com\ttag1,tag2"]),
    (3, ["1\ttitle1", "2\ttitle2"]),
    (4, ["1\thttp://url1.com\ttitle1\ttag1", "2\thttp://url2.com\ttitle2\ttag1,tag2"]),
    (5, ["1\ttitle1\ttag1", "2\ttitle2\ttag1,tag2"]),
    (10, ["http://url1.com", "http://url2.com"]),
    (20, ["http://url1.com\ttag1", "http://url2.com\ttag1,tag2"]),
    (30, ["title1", "title2"]),
    (40, ["http://url1.com\ttitle1\ttag1", "http://url2.com\ttitle2\ttag1,tag2"]),
    (50, ["title1\ttag1", "title2\ttag1,tag2"]),
])
def test_print_rec_with_filter(capfd, field_filter, exp_res):
    records = [(1, "http://url1.com", "title1", ",tag1,", "desc1"),
               (2, "http://url2.com", "title2", ",tag1,tag2,", "desc2")]
    print_rec_with_filter(records, field_filter)
    assert capfd.readouterr().out == ''.join(f'{s}\n' for s in exp_res)


@pytest.mark.parametrize(
    "taglist, exp_res",
    [
        ["tag1, tag2+3", ([",tag1,", ",tag2+3,"], "OR", None)],
        ["tag1 + tag2-3 + tag4", ([",tag1,", ",tag2-3,", ",tag4,"], "AND", None)],
        ["tag1, tag2-3 - tag4, tag5", ([",tag1,", ",tag2-3,"], "OR", ",tag4,|,tag5,")],
        ["tag1,", ([",tag1,"], "OR", None)],
        [",tag1,, tag2 - tag4,", ([",tag1,", ",tag2,"], "OR", ",tag4,")],
        [", ,", ([], "OR", None)],
        ["- tag4,", ([""], "OR", ",tag4,")],
        ["- ,", ([], "OR", None)],
    ],
)
def test_prep_tag_search(taglist, exp_res):
    """test prep_tag_search helper function"""

    results = prep_tag_search(taglist)
    assert results == exp_res


@pytest.mark.parametrize(
    "nav, is_editor_valid_retval, edit_rec_retval",
    list(product(
        ["w", [None, None, 1], [None, None, "string"]],
        [True, False],
        [[mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock()], None],
    )),
)
def test_edit_at_prompt(nav, is_editor_valid_retval, edit_rec_retval):
    """test func."""
    obj = mock.Mock()
    editor = mock.Mock()
    with mock.patch("buku.get_system_editor", return_value=editor), mock.patch(
        "buku.is_editor_valid", return_value=is_editor_valid_retval
    ), mock.patch("buku.edit_rec", return_value=edit_rec_retval) as m_edit_rec:
        import buku

        buku.edit_at_prompt(obj, nav)
        # test
        if nav == "w" and not is_editor_valid_retval:
            return
        if nav == "w":
            m_edit_rec.assert_called_once_with(editor, "", None, buku.DELIM, None)
        elif buku.is_int(nav[2:]):
            obj.edit_update_rec.assert_called_once_with(int(nav[2:]))
            return
        else:
            editor = nav[2:]
        m_edit_rec.assert_called_once_with(editor, "", None, buku.DELIM, None)
        if edit_rec_retval is not None:
            obj.add_rec(*edit_rec_retval)


@pytest.mark.parametrize('single_record', [True, False])
@pytest.mark.parametrize('field_filter', [0, 1, 2, 3, 4, 5, 10, 20, 30, 40, 50])
def test_format_json(field_filter, single_record):
    resultset = [[f'<row{x}>' for x in range(5)]]
    fields = FIELD_FILTER.get(field_filter, ALL_FIELDS)
    marks = {}
    if 'id' in fields:
        marks['index'] = '<row0>'
    if 'url' in fields:
        marks['uri'] = '<row1>'
    if 'title' in fields:
        marks['title'] = '<row2>'
    if 'tags' in fields:
        marks['tags'] = 'row3'
    if 'desc' in fields:
        marks['description'] = '<row4>'
    if not single_record:
        marks = [marks]

    with mock.patch("buku.json") as m_json:
        import buku

        res = buku.format_json(resultset, single_record, field_filter)
        m_json.dumps.assert_called_once_with(marks, sort_keys=True, indent=4)
        assert res == m_json.dumps.return_value


@pytest.mark.parametrize(
    "string, exp_res",
    [
        ("string", False),
        ("12", True),
        ("12.1", False),
    ],
)
def test_is_int(string, exp_res):
    """test func."""
    import buku

    assert exp_res == buku.is_int(string)


@pytest.mark.parametrize(
    "url, opened_url, platform",
    [
        ["http://example.com", "http://example.com", "linux"],
        ["example.com", "http://example.com", "linux"],
        ["http://example.com", "http://example.com", "win32"],
    ],
)
def test_browse(url, opened_url, platform):
    """test func."""
    with mock.patch("buku.webbrowser") as m_webbrowser, mock.patch("buku.sys") as m_sys, mock.patch("buku.os"):
        m_sys.platform = platform
        get_func_retval = mock.Mock()
        m_webbrowser.get.return_value = get_func_retval
        import buku

        buku.browse.suppress_browser_output = True
        buku.browse.override_text_browser = False
        buku.browse(url)
        if platform == "win32":
            m_webbrowser.open.assert_called_once_with(opened_url, new=2)
        else:
            get_func_retval.open.assert_called_once_with(opened_url, new=2)


@pytest.mark.parametrize("status_code, latest_release", list(product([200, 404], [True, False])))
def test_check_upstream_release(status_code, latest_release):
    """test func."""
    resp = mock.Mock()
    resp.status = status_code
    m_manager = mock.Mock()
    m_manager.request.return_value = resp
    with mock.patch("buku.urllib3") as m_urllib3, mock.patch("buku.print") as m_print:
        import buku

        if latest_release:
            latest_version = "v{}".format(buku.__version__)
        else:
            latest_version = "v0"
        m_urllib3.PoolManager.return_value = m_manager
        resp.data.decode.return_value = json.dumps([{"tag_name": latest_version}])
        buku.check_upstream_release()
        if status_code != 200:
            return
        len(m_print.mock_calls) == 1


@pytest.mark.parametrize(
    "exp, item, exp_res",
    [
        ("cat.y", "catty", True),
        ("cat.y", "caty", False),
    ],
)
def test_regexp(exp, item, exp_res):
    """test func."""
    import buku

    res = buku.regexp(exp, item)
    assert res == exp_res


@pytest.mark.parametrize("token, exp_res", [("text", ",text,")])
def test_delim_wrap(token, exp_res):
    """test func."""
    import buku

    res = buku.delim_wrap(token)
    assert res == exp_res


def test_read_in():
    """test func."""
    message = mock.Mock()
    with mock.patch("buku.disable_sigint_handler"), mock.patch("buku.enable_sigint_handler"), mock.patch(
        "buku.input", return_value=message
    ):
        import buku

        res = buku.read_in(msg=mock.Mock())
        assert res == message


def test_sigint_handler_with_mock():
    """test func."""
    with mock.patch("buku.os") as m_os:
        import buku

        buku.sigint_handler(mock.Mock(), mock.Mock())
        m_os._exit.assert_called_once_with(1)


def test_get_system_editor():
    """test func."""
    with mock.patch("buku.os") as m_os:
        import buku

        res = buku.get_system_editor()
        assert res == m_os.environ.get.return_value
        m_os.environ.get.assert_called_once_with("EDITOR", "none")


@pytest.mark.parametrize(
    "editor, exp_res",
    [
        ("none", False),
        ("0", False),
        ("random_editor", True),
    ],
)
def test_is_editor_valid(editor, exp_res):
    """test func."""
    import buku

    assert buku.is_editor_valid(editor) == exp_res


@pytest.mark.parametrize(
    "url, title_in, tags_in, desc",
    list(product(
        [None, "example.com"],
        [None, "", "title"],
        [None, "", "-", "tag1,tag2", ",tag1,tag2,", ",,,,,"],
        [None, "", "-", "description"],
    )),
)
def test_to_temp_file_content(url, title_in, tags_in, desc):
    """test func."""
    import buku

    if desc is None:
        desc_text = "\n"
    elif desc == "":
        desc_text = "-"
    else:
        desc_text = desc
    if title_in is None:
        title_text = ""
    elif title_in == "":
        title_text = "-"
    else:
        title_text = title_in
    res = buku.to_temp_file_content(url, title_in, tags_in, desc)
    lines = """# Lines beginning with "#" will be stripped.
# Add URL in next line (single line).{}
# Add TITLE in next line (single line). Leave blank to web fetch, "-" for no title.{}
# Add comma-separated TAGS in next line (single line).{}
# Add COMMENTS in next line(s). Leave blank to web fetch, "-" for no comments.{}""".format(
        "".join(["\n", url]) if url is not None else "",
        "".join(["\n", title_text]),
        "".join(["\n", ",".join([x for x in tags_in.split(",") if x])]) if tags_in else "\n",
        "".join(["\n", desc_text]),
    )
    assert res == lines


@pytest.mark.parametrize(
    "content, exp_res",
    [
        ("", None),
        ("#line1\n#line2", None),
        (
            "\n".join(
                [
                    "example.com",
                    "title",
                    "tags",
                    "desc",
                ]
            ),
            ("example.com", "title", ",tags,", "desc"),
        ),
    ],
)
def test_parse_temp_file_content(content, exp_res):
    """test func."""
    import buku

    res = buku.parse_temp_file_content(content)
    assert res == exp_res


@pytest.mark.skip(reason="can't patch subprocess")
def test_edit_rec():
    """test func."""
    editor = "nanoe"
    args = ("url", "title_in", "tags_in", "desc")
    with mock.patch("buku.to_temp_file_content"), mock.patch("buku.os"), mock.patch("buku.open"), mock.patch(
        "buku.parse_temp_file_content"
    ) as m_ptfc:
        import buku

        res = buku.edit_rec(editor, *args)
        assert res == m_ptfc.return_value


@pytest.mark.skipif(sys.platform != 'win32', reason='only Windows needs help finding non-.exe editors')
@pytest.mark.parametrize('extension', ['.cmd', '.bat'])
def test_edit_rec_non_exe_editor_on_path(tmp_path, monkeypatch, extension):
    """The editor is found on PATH even when it isn't an .exe, like code.cmd."""
    import buku

    editor = tmp_path / ('fake-editor' + extension)
    editor.touch()
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ['PATH'])

    with mock.patch('subprocess.call', return_value=0) as m_call:
        res = buku.edit_rec('fake-editor', 'https://example.com', 'title', ',tag,', 'desc')

    assert res is not None, f'failed to access {editor}'
    command = m_call.call_args.args[0]
    assert os.path.normcase(command[0]) == os.path.normcase(str(editor))


@pytest.mark.parametrize("argv, pipeargs, isatty", list(product(["argv"], [None, []], [True, False])))
def test_piped_input(argv, pipeargs, isatty):
    """test func."""
    with mock.patch("buku.sys") as m_sys:
        m_sys.stdin.isatty.return_value = isatty
        m_sys.stdin.readlines.return_value = "arg1\narg2"
        import buku

        if pipeargs is None and not isatty:
            with pytest.raises(TypeError):
                buku.piped_input(argv, pipeargs)
            return
        buku.piped_input(argv, pipeargs)


class TestHelpers(unittest.TestCase):

    # @unittest.skip('skipping')
    # @unittest.skip('skipping')
    def test_is_int(self):
        self.assertTrue(is_int("0"))
        self.assertTrue(is_int("1"))
        self.assertTrue(is_int("-1"))
        self.assertFalse(is_int(""))
        self.assertFalse(is_int("one"))


# This test fails because we use os._exit() now
@unittest.skip("skipping")
def test_sigint_handler(capsys):
    try:
        # sending SIGINT to self
        os.kill(os.getpid(), signal.SIGINT)
    except SystemExit as error:
        out, err = capsys.readouterr()
        # assert exited with 1
        assert error.args[0] == 1
        # assert proper error message
        assert out == ""
        assert err == "\nInterrupted.\n"


def test_fetch_data_survives_poolmanager_failure():
    """A malformed proxy URL (or any PoolManager construction failure) must
    not crash with UnboundLocalError; the designed graceful fallback returns
    FetchResult(url) so the bookmark is still added without fetched metadata."""
    import buku

    with mock.patch("buku.get_PoolManager", side_effect=ValueError("invalid proxy")):
        res = buku.fetch_data("https://example.com/")
    assert res == FetchResult("https://example.com/")


def test_fetch_data_delays_before_forbidden_retry():
    import buku

    forbidden = mock.Mock(status=403)
    success = mock.Mock(status=200)
    success.retries.history = []
    manager = mock.Mock()
    manager.request.side_effect = [forbidden, success]

    with mock.patch("buku.MYHEADERS", {}), \
            mock.patch("buku.get_PoolManager", return_value=manager), \
            mock.patch("buku.get_data_from_page", return_value=("title", "", "")), \
            mock.patch("buku.time.sleep") as sleep:
        result = buku.fetch_data("https://example.com/")

    assert result.title == "title"
    assert [call.args[1] for call in manager.request.call_args_list] == [
        "https://example.com/",
        "https://example.com",
    ]
    sleep.assert_called_once_with(1)


@pytest.mark.slow
def test_fetch_data_does_not_wait_on_retry_after():
    """A 429 with Retry-After must be reported, not retried (#944)."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    import buku

    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(429)
            self.send_header('Retry-After', '120')
            self.send_header('Content-Length', '0')
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = 'http://127.0.0.1:%d/wiki/Tunnel' % server.server_port
    try:
        with mock.patch('buku.MYHEADERS', {'User-Agent': buku.USER_AGENT}), mock.patch('buku.MYPROXY', None), \
                mock.patch('urllib3.util.retry.time.sleep') as sleep:
            res = buku.fetch_data(url)
    finally:
        server.shutdown()
        server.server_close()

    sleep.assert_not_called()
    assert hits == ['/wiki/Tunnel']
    assert res == FetchResult(url, fetch_status=429)


@pytest.mark.slow
@pytest.mark.parametrize('redirects, status, path', [
    ({'/docs/old': (301, '/docs/new')}, 301, '/docs/new'),
    ({'/docs/old': (308, 'new?a=1')}, 308, '/docs/new?a=1'),
    ({'/docs/old': (301, '/v2/old'), '/v2/old': (301, 'new')}, 301, '/v2/new'),
    ({'/docs/old': (301, '/v2/old'), '/v2/old': (302, 'new')}, 301, '/v2/old'),
    ({'/docs/old': (302, '/docs/new')}, 200, '/docs/old'),
])
def test_fetch_data_relative_redirect(redirects, status, path):
    """A relative Location must be resolved against the URL it was received from."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    import buku

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            code, location = redirects.get(self.path, (200, None))
            self.send_response(code)
            if location:
                self.send_header('Location', location)
            self.send_header('Content-Length', '0')
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host = 'http://127.0.0.1:%d' % server.server_port
    try:
        with mock.patch('buku.MYHEADERS', {'User-Agent': buku.USER_AGENT}), mock.patch('buku.MYPROXY', None):
            res = buku.fetch_data(host + '/docs/old')
    finally:
        server.shutdown()
        server.server_close()

    assert (res.url, res.fetch_status) == (host + path, status)


@pytest.mark.vcr("tests/vcr_cassettes/test_fetch_data_with_url.yaml")
@pytest.mark.parametrize(
    "url, exp_res",
    [
        ["http://example.com.", {'bad': True}],
        ["http://example.com", {'title': 'Example Domain', 'fetch_status': 200}],
        ["http://example.com/page1.txt", {'mime': True, 'fetch_status': 404}],
        ["about:new_page", {'bad': True}],
        ["chrome://version/", {'bad': True}],
        ["chrome://version/", {'bad': True}],
        # [
        #     'http://4pda.ru/forum/index.php?showtopic=182463&st=1640#entry6044923',
        #     {'title': 'Samsung GT-I5800 Galaxy 580 - Обсуждение - 4PDA',
        #      'desc':  'Samsung GT-I5800 Galaxy 580 - Обсуждение - 4PDA',
        #      'fetch_status': 200},
        # ],
        [
            "https://www.google.ru/search?"
            "newwindow=1&safe=off&q=xkbcomp+alt+gr&"
            "oq=xkbcomp+alt+gr&"
            "gs_l=serp.3..33i21.28976559.28977886.0."
            "28978017.6.6.0.0.0.0.167.668.0j5.5.0....0...1c.1.64."
            "serp..1.2.311.06cSKPTLo18",
            {'title': 'xkbcomp alt gr', 'fetch_status': 200},
        ],
        [
            "http://www.vim.org/scripts/script.php?script_id=4641",
            {'title': 'mlessnau_case - "in-case" selection, deletion and substitution for underscore, camel, mixed case : vim online',
             'fetch_status': 200},
        ],
    ],
    ids=lambda s: (s.split('?')[0] + '~' if isinstance(s, str) and '?' in s else None),
)
def test_fetch_data_with_url(url, exp_res):
    """test func."""
    import urllib3

    import buku

    buku.urllib3 = urllib3
    buku.myproxy = None
    res = buku.fetch_data(url)
    if urlparse(url).netloc == "www.google.ru":
        res = res._replace(title=res.title.split(' - ')[0])
    assert res == FetchResult(url, **exp_res)


@pytest.mark.parametrize(
    "url, exp_res",
    [
        ("http://example.com", False),
        ("apt:package1,package2,package3", True),
        ("apt://firefox", True),
        ("file:///tmp/vim-markdown-preview.html", True),
        ("place:sort=8&maxResults=10", True),
    ],
)
def test_is_nongeneric_url(url, exp_res):
    import buku

    res = buku.is_nongeneric_url(url)
    assert res == exp_res


@pytest.mark.parametrize('tags, newtag, exp_tags', [
    ('', None, ','), ('', 'new tag', ',new tag,'),
    ('foo, bar, baz', None, ',bar,baz,foo,'),
    ('foo, bar, baz', 'new tag', ',bar,baz,foo,new tag,'),
])
@pytest.mark.parametrize('title', ['Bookmark title', '', None])
@pytest.mark.parametrize('url', ['http://example.com', 'javascript:void(0)', ''])
def test_import_md(tmpdir, url, title, tags, newtag, exp_tags):
    from buku import import_md

    p = tmpdir.mkdir("importmd").join("test.md")
    print(line := (f'<{url}>' if title is None else f'[{title}]({url})') +
                  ('' if not tags else f' <!-- TAGS: {tags} -->'))
    p.write(line)
    res = list(import_md(p.strpath, newtag))
    assert res == ([] if not url else  # `<>` and `[title]()` are not valid
                   [(url, title or '', exp_tags, None, 0, True, False)])

@pytest.mark.parametrize('newtag, exp_res', [
    (None, ('http://example.com', 'text1', ',', None, 0, True, False)),
    ('tag1', ('http://example.com', 'text1', ',tag1,', None, 0, True, False)),
])
@pytest.mark.parametrize('extension', ['.rss', '.atom'])
def test_import_rss(tmpdir, extension, newtag, exp_res):
    from buku import import_rss

    p = tmpdir.mkdir('importrss').join('test' + extension)
    p.write(
        '<feed xmlns="http://www.w3.org/2005/Atom">\n'
        '    <title>Bookmarks</title>\n'
        '    <generator uri="https://github.com/jarun/buku">buku</generator>\n'
        '    <entry>\n'
        '        <title>text1</title>\n'
        '        <link href="http://example.com"/>\n'
        '    </entry>\n'
        '</feed>\n')
    res = list(import_rss(p.strpath, newtag))
    assert res[0] == exp_res

@pytest.mark.parametrize('links, expected', [
    ('<link rel="self" href="https://example.org/feed/1"/><link rel="alternate" href="https://example.org/story"/>',
     'https://example.org/story'),
    ('<link/><link href="https://example.org/story"/>', 'https://example.org/story'),
    ('<link rel="self" href="https://example.org/feed/1"/>', 'https://example.org/feed/1'),
])
def test_import_rss_prefers_alternate_link(tmp_path, links, expected):
    from buku import import_rss

    feed = tmp_path / 'links.atom'
    feed.write_text('<feed xmlns="http://www.w3.org/2005/Atom"><entry>' + links + '</entry></feed>', encoding='utf-8')
    assert [row[0] for row in import_rss(str(feed), None)] == [expected]


@pytest.mark.parametrize('entry_xml, exp_res', [
    # entry without <title> is imported with no title
    ('<entry><link href="http://example.com"/></entry>',
     ('http://example.com', None, ',', None, 0, True, False)),
    # <category> without a term attribute does not abort the import
    ('<entry><title>text1</title><link href="http://example.com"/><category scheme="x"/></entry>',
     ('http://example.com', 'text1', ',', None, 0, True, False)),
])
def test_import_rss_skips_malformed_entries(tmpdir, entry_xml, exp_res):
    """Entries with missing title or category term do not crash the importer (see issue #932)."""
    from buku import import_rss

    p = tmpdir.mkdir('importrss').join('test.rss')
    p.write(
        '<feed xmlns="http://www.w3.org/2005/Atom">\n'
        '    <title>Bookmarks</title>\n'
        '    ' + entry_xml + '\n'
        '</feed>\n')
    res = list(import_rss(p.strpath, None))
    assert res == [exp_res]

def test_import_rss_skips_entries_without_link(tmpdir):
    """An entry without a usable link cannot become a bookmark (see issue #932)."""
    from buku import import_rss

    p = tmpdir.mkdir('importrss').join('test.rss')
    p.write(
        '<feed xmlns="http://www.w3.org/2005/Atom">\n'
        '    <title>Bookmarks</title>\n'
        '    <entry><title>no link here</title></entry>\n'
        '    <entry><title>ok</title><link href="http://example.com"/></entry>\n'
        '</feed>\n')
    res = list(import_rss(p.strpath, None))
    assert res == [('http://example.com', 'ok', ',', None, 0, True, False)]


@pytest.mark.parametrize('desc', [
    'desc with & ampersand "quotes" and <angle> chars',
    '<p>foo</p><p>bar</p>',  # description that is itself HTML must round-trip too
])
@pytest.mark.parametrize('extension', ['.rss', '.atom'])
def test_import_rss_export_roundtrip(tmpdir, extension, desc):
    """Description must survive a buku RSS/Atom export -> import round-trip (issue #936)."""
    from buku import BookmarkVar, convert_bookmark_set, import_rss

    data = convert_bookmark_set(
        [BookmarkVar(1, 'http://example.com', 'title & more', ',tag one,tag two,', desc)],
        'rss')['data']
    p = tmpdir.mkdir('roundtrip').join('test' + extension)
    p.write(data)

    for _ in range(3):  # corruption used to accumulate with every round-trip
        res = list(import_rss(p.strpath, None))
        assert res == [('http://example.com', 'title & more', ',tag one,tag two,', desc, 0, True, False)]
        data = convert_bookmark_set(
            [BookmarkVar(1, res[0][0], res[0][1], res[0][2], res[0][3])], 'rss')['data']
        p.write(data)


@pytest.mark.parametrize('content, exp_desc', [
    # html content is entity-unescaped but otherwise preserved verbatim;
    # in particular the <p> wrapper of feed content is not stripped
    ('<![CDATA[<p>foo</p><p>bar</p>]]>', '<p>foo</p><p>bar</p>'),
    ('<![CDATA[<p>desc with &amp; ampersand</p>]]>', '<p>desc with & ampersand</p>'),
    ('<![CDATA[plain text]]>', 'plain text'),
    ('<![CDATA[<p>&lt;b&gt;bold&lt;/b&gt;</p>]]>', '<p><b>bold</b></p>'),
])
def test_import_rss_html_content(tmpdir, content, exp_desc):
    """html content must be unescaped on import, without stripping wrappers (issue #936)."""
    from buku import import_rss

    p = tmpdir.mkdir('htmlcontent').join('test.rss')
    p.write(f'''<feed xmlns="http://www.w3.org/2005/Atom">
        <entry>
            <title>text1</title>
            <link href="http://example.com"/>
            <content type="html">{content}</content>
        </entry>
    </feed>
    ''')
    res = list(import_rss(p.strpath, None))
    assert res[0][3] == exp_desc

@pytest.mark.parametrize('tags, newtag, exp_tags', [
    ('', None, ','), ('', 'new tag', ',new tag,'),
    ('tag1: ::tag2:tag::3:tag4:: :tag:::5: ta g::6:: ', None, ',tag1,:tag2,tag:3,tag4:,tag::5,ta g:6:,'),
    ('tag1: ::tag2:tag::3:tag4:: :tag:::5: ta g::6:: ', 'new tag', ',new tag,tag1,:tag2,tag:3,tag4:,tag::5,ta g:6:,'),
])
@pytest.mark.parametrize('title', ['Bookmark title', '', None])
@pytest.mark.parametrize('url', ['http://example.com', 'javascript:void(0)', ''])
def test_import_org(tmpdir, url, title, tags, newtag, exp_tags):
    from buku import import_org

    p = tmpdir.mkdir("importorg").join("test.org")
    print(line := (f'[[{url}]]' if title is None else f'[[{url}][{title}]]') +
                  ('' if not tags else f' :{tags}:'))
    p.write(line)
    res = list(import_org(p.strpath, newtag))
    assert res == ([] if not url or title == '' else  # `[[]]`, `[[][title]]` and `[[url][]]` are not valid
                   [(url, title or '', exp_tags, None, 0, True, False)])


@pytest.mark.parametrize(
    "html_text, exp_res",
    [
        (
            """<DT><A HREF="https://github.com/j" ADD_DATE="1360951967" PRIVATE="1" TAGS="tag1,tag2">GitHub</A>
<DD>comment for the bookmark here
<a> </a>""",
            (
                (
                    "https://github.com/j",
                    "GitHub",
                    ",tag1,tag2,",
                    "comment for the bookmark here",
                    0,
                    True,
                    False,
                ),
            ),
        ),
        (
            """DT><A HREF="https://github.com/j" ADD_DATE="1360951967" PRIVATE="1" TAGS="tag1,tag2">GitHub</A>
            <DD>comment for the bookmark here
            <a>second line of the comment here</a>""",
            (
                (
                    "https://github.com/j",
                    "GitHub",
                    ",tag1,tag2,",
                    "comment for the bookmark here",
                    0,
                    True,
                    False,
                ),
            ),
        ),
        (
            """DT><A HREF="https://github.com/j" ADD_DATE="1360951967" PRIVATE="1" TAGS="tag1,tag2">GitHub</A>
            <DD>comment for the bookmark here
            second line of the comment here
            third line of the comment here
            <DT><A HREF="https://news.com/" ADD_DATE="1360951967" PRIVATE="1" TAGS="tag1,tag2,tag3">News</A>""",
            (
                (
                    "https://github.com/j",
                    "GitHub",
                    ",tag1,tag2,",
                    "comment for the bookmark here\n            "
                    "second line of the comment here\n            "
                    "third line of the comment here",
                    0,
                    True,
                    False,
                ),
                ("https://news.com/", "News", ",tag1,tag2,tag3,", None, 0, True, False),
            ),
        ),
        (
            """DT><A HREF="https://github.com/j" ADD_DATE="1360951967" PRIVATE="1" TAGS="tag1,tag2">GitHub</A>
            <DD>comment for the bookmark here""",
            (
                (
                    "https://github.com/j",
                    "GitHub",
                    ",tag1,tag2,",
                    "comment for the bookmark here",
                    0,
                    True,
                    False,
                ),
            ),
        ),
    ],
)
def test_import_html(html_text, exp_res):
    """test method."""
    from bs4 import BeautifulSoup

    from buku import import_html

    html_soup = BeautifulSoup(html_text, "html.parser")
    res = list(import_html(html_soup, False, None))
    for item, exp_item in zip(res, exp_res):
        assert item == exp_item, "Actual item:\n{}".format(item)


def test_import_html_and_add_parent():
    from bs4 import BeautifulSoup

    from buku import import_html

    html_text = """<DT><H3>1s (blah,blah)</H3>
<DL><p>
<DT><A HREF="http://example.com/"></A>"""
    exp_res = ("http://example.com/", None, ",1s (blah blah),", None, 0, True, False)
    html_soup = BeautifulSoup(html_text, "html.parser")
    res = list(import_html(html_soup, True, None))
    assert res[0] == exp_res


@pytest.mark.parametrize(
    "add_all_parent, exp_res",
    [
        (
            True,
            [
                ("http://example11.com", None, ",folder11,", None, 0, True, False),
                (
                    "http://example12.com",
                    None,
                    ",folder11,folder12,",
                    None,
                    0,
                    True,
                    False,
                ),
                (
                    "http://example13.com",
                    None,
                    ",folder11,folder12,folder13 (blah blah),tag3,tag4,",
                    None,
                    0,
                    True,
                    False,
                ),
                (
                    "http://example121.com",
                    None,
                    ",folder11,folder12,folder121,",
                    None,
                    0,
                    True,
                    False,
                ),
            ],
        ),
        (
            False,
            [
                ("http://example11.com", None, ",folder11,", None, 0, True, False),
                ("http://example121.com", None, ",folder121,", None, 0, True, False),
                ("http://example12.com", None, ",folder12,", None, 0, True, False),
                ("http://example13.com", None, ",folder13 (blah blah),tag3,tag4,", None, 0, True, False),
            ],
        ),
    ],
)
def test_import_html_and_add_all_parent(add_all_parent, exp_res):
    from bs4 import BeautifulSoup

    from buku import import_html

    html_text = """
<DL><p>
<DT><H3>Folder01</H3><DL><p>
    <DT><A HREF="http://example01.com"></A></DT>
    <DT><H3>Folder02</H3><DL><p>
        <DT><A HREF="http://example02.com"></A></DT>
        <DT><H3>Folder03</H3><DL><p>
            <DT><A HREF="http://example03.com" TAGS="tag1,tag2"></A></DT>
        </DL><p></DT>
    </DL><p></DT>
</DL><p></DT>
<DT><H3>Folder11</H3><DL><p>
    <DT><A HREF="http://example11.com"></A></DT>
    <DT><H3>Folder12</H3><DL><p>
        <DT><H3>Folder121</H3><DL><p>
            <DT><A HREF="http://example121.com"></A></DT>
        </DL><p></DT>
        <DT><A HREF="http://example12.com"></A></DT>
        <DT><H3>Folder13 (blah,blah)</H3><DL><p>
            <DT><A HREF="http://example13.com" TAGS="tag3,tag4"></A></DT>
        </DL><p></DT>
    </DL><p></DT>
</DL><p></DT></DL>
"""
    html_soup = BeautifulSoup(html_text, "html.parser")
    res = list(import_html(html_soup, True, None, add_all_parent))  # pylint: disable=E1121
    assert check_import_html_results_contains(res, exp_res)


def test_import_html_and_new_tag():
    from bs4 import BeautifulSoup

    from buku import import_html

    html_text = """<DT><A HREF="https://github.com/j" TAGS="tag1,tag2">GitHub</A>
<DD>comment for the bookmark here"""
    exp_res = (
        "https://github.com/j",
        "GitHub",
        ",tag1,tag2,tag3,",
        "comment for the bookmark here",
        0,
        True,
        False,
    )
    html_soup = BeautifulSoup(html_text, "html.parser")
    res = list(import_html(html_soup, False, "tag3"))
    assert res[0] == exp_res


@pytest.mark.parametrize('profiles, expected', [
    (dedent('''
    [Profile3]
    Name=ABCD
    IsRelative=0
    Path=/path/to/removable/drive/ABCD
    Default=1

    [Install4F96D1932A9F858E]
    Default=/path/to/custom/path/my-main-profile
    Locked=1

    [Profile1]
    Name=Main
    IsRelative=0
    Path=/path/to/custom/path/main-profile

    [Profile0]
    Name=default
    IsRelative=1
    Path=zsq8tck1.default-release

    [InstallD087BC9767A4CB84]
    Default=1koqf71l.default-nightly
    Locked=1

    [General]
    StartWithLastProfile=1
    Version=2
    '''), ['/path/to/custom/path/my-main-profile', '1koqf71l.default-nightly']),
    (dedent('''
    [Profile3]
    Name=ABCD
    IsRelative=0
    Path=/path/to/removable/drive/ABCD
    Default=1

    [Profile1]
    Name=Main
    IsRelative=0
    Path=/path/to/custom/path/my-main-profile

    [Profile0]
    Name=default
    IsRelative=1
    Path=zsq8tck1.default-release

    [General]
    StartWithLastProfile=1
    Version=2
    '''), ['/path/to/removable/drive/ABCD', 'zsq8tck1.default-release']),
    ('', []), (None, []),
])
@mock.patch('os.path.exists')
def test_get_firefox_profile_names(_os_path_exists, profiles, expected):
    _os_path_exists.return_value = profiles is not None
    with mock.patch.object(ConfigParser, 'read', lambda self, _: self.read_string(profiles)):
        import buku
        assert buku.get_firefox_profile_names('') == expected

@pytest.mark.parametrize('profiles, specified, expected', [
    ({'~/profiles': ['foo', '/bar/baz']}, None, {
        'foo': os.path.join('~/profiles', 'foo', 'places.sqlite'),
        '/bar/baz': os.path.join('/bar/baz', 'places.sqlite'),
    }),
    ({'~/profiles': ['foo', '/bar/baz']}, 'qux', {'qux': os.path.join('~/profiles', 'qux', 'places.sqlite')}),
    ({'~/profiles': []}, '/grue/xyzzy', {'/grue/xyzzy': os.path.join('/grue/xyzzy', 'places.sqlite')}),
    ({'~/profiles': ['foo', 'bar'], '~/.config/profiles': ['foo', 'baz']}, None, {
        'foo': os.path.join('~/profiles', 'foo', 'places.sqlite'),  # for collisions, prefer 1st dir
        'bar': os.path.join('~/profiles', 'bar', 'places.sqlite'),
        'baz': os.path.join('~/.config/profiles', 'baz', 'places.sqlite'),
    }),
])
def test_get_firefox_db_paths(profiles, specified, expected):
    with mock.patch('buku.get_firefox_profile_names', side_effect=profiles.values()):
        import buku
        assert buku.get_firefox_db_paths(*profiles.keys(), specified=specified) == expected


@pytest.mark.parametrize(
    "platform, params",
    [
        ["linux", ["xsel", "-b", "-i"]],
        ["freebsd", ["xsel", "-b", "-i"]],
        ["openbsd", ["xsel", "-b", "-i"]],
        ["darwin", ["pbcopy"]],
        ["win32", ["clip"]],
        ["random", None],
    ],
)
def test_copy_to_clipboard(platform, params):
    # m_popen = mock.Mock()
    content = mock.Mock()
    m_popen_retval = mock.Mock()
    platform_recognized = platform.startswith(("linux", "freebsd", "openbsd")) or platform in ("darwin", "win32")
    with mock.patch("buku.sys") as m_sys, mock.patch("buku.Popen", return_value=m_popen_retval) as m_popen, mock.patch(
        "buku.shutil.which", return_value=True
    ):
        m_sys.platform = platform
        import subprocess

        from buku import copy_to_clipboard

        copy_to_clipboard(content)
        if platform_recognized:
            m_popen.assert_called_once_with(
                params,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            m_popen_retval.communicate.assert_called_once_with(content)
        else:
            logging.info("popen is called {} on unrecognized platform".format(m_popen.call_count))


@pytest.mark.parametrize(
    "export_type, exp_res",
    [
        ["random", None],
        [
            'html',
            '<!DOCTYPE NETSCAPE-Bookmark-file-1>\n\n'
            '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">\n'
            '<TITLE>Bookmarks</TITLE>\n<H1>Bookmarks</H1>\n\n<DL><p>\n'
            '    <DT><H3 ADD_DATE="1556430615" LAST_MODIFIED="1556430615" PERSONAL_TOOLBAR_FOLDER="true">buku bookmarks</H3>\n'
            '    <DL><p>\n'
            '        <DT><A HREF="http://example.com" ADD_DATE="1556430615" LAST_MODIFIED="1556430615"></A>\n'
            '        <DT><A HREF="http://example.org" ADD_DATE="1556430615" LAST_MODIFIED="1556430615" TAGS="bar,baz,foo"></A>\n'
            '        <DT><A HREF="http://google.com" ADD_DATE="1556430615" LAST_MODIFIED="1556430615" TAGS="bar,baz,foo">Google</A>\n'
            '    </DL><p>\n</DL><p>',
        ],
        [
            'org',
            '* [[http://example.com]]\n'
            '* [[http://example.org]] :bar:baz:foo:\n'
            '* [[http://google.com][Google]] :bar:baz:foo:\n',
        ],
        [
            'markdown',
            '- <http://example.com>\n'
            '- <http://example.org> <!-- TAGS: bar,baz,foo -->\n'
            '- [Google](http://google.com) <!-- TAGS: bar,baz,foo -->\n',
        ],
        [
            'rss',
            '<feed xmlns="http://www.w3.org/2005/Atom">\n'
            '    <title>Bookmarks</title>\n'
            '    <generator uri="https://github.com/jarun/buku">buku</generator>\n'
            '    <entry>\n'
            '        <title></title>\n'
            '        <link href="http://example.com" rel="alternate" type="text/html"/>\n'
            '        <id>1</id>\n'
            '    </entry>\n'
            '    <entry>\n'
            '        <title></title>\n'
            '        <link href="http://example.org" rel="alternate" type="text/html"/>\n'
            '        <id>2</id>\n'
            '        <category term="bar"/>\n'
            '        <category term="baz"/>\n'
            '        <category term="foo"/>\n'
            '    </entry>\n'
            '    <entry>\n'
            '        <title>Google</title>\n'
            '        <link href="http://google.com" rel="alternate" type="text/html"/>\n'
            '        <id>3</id>\n'
            '        <category term="bar"/>\n'
            '        <category term="baz"/>\n'
            '        <category term="foo"/>\n'
            '    </entry>\n'
            '</feed>',
        ],
        [
            'xbel',
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE xbel PUBLIC "+//IDN python.org//DTD XML Bookmark Exchange Language 1.0//EN//XML"'
            ' "http://pyxml.sourceforge.net/topics/dtds/xbel.dtd">\n\n'
            '<xbel version="1.0">\n'
            '    <bookmark href="http://example.com">\n'
            '        <title></title>\n'
            '    </bookmark>\n'
            '    <bookmark href="http://example.org" TAGS="bar,baz,foo">\n'
            '        <title></title>\n'
            '    </bookmark>\n'
            '    <bookmark href="http://google.com" TAGS="bar,baz,foo">\n'
            '        <title>Google</title>\n'
            '    </bookmark>\n'
            '</xbel>'
        ],
    ],
)
def test_convert_bookmark_set(export_type, exp_res, monkeypatch):
    import buku
    from buku import convert_bookmark_set

    bms = [
        (1, "http://example.com", "", ",", "", 0),
        (2, "http://example.org", None, ",bar,baz,foo,", "", 0),
        (3, "http://google.com", "Google", ",bar,baz,foo,", "", 0),
    ]
    if export_type == "random":
        with pytest.raises(AssertionError):
            convert_bookmark_set(bms, export_type=export_type)
    else:

        def return_fixed_number():
            return 1556430615

        monkeypatch.setattr(buku.time, "time", return_fixed_number)
        res = convert_bookmark_set(bms, export_type=export_type)
        assert res["count"] == 3
        assert exp_res == res["data"]


@pytest.mark.parametrize('export_type, importer', [('markdown', 'import_md'), ('org', 'import_org')])
def test_convert_bookmark_set_multiline_title(tmpdir, export_type, importer):
    import buku

    bms = [(1, 'http://example.com', 'line one\nline two', ',foo,', '', 0),
           (2, 'http://example.org', 'line one\r\n  line two', ',foo,', '', 0),
           (3, 'http://google.com', 'Google', ',foo,', '', 0)]
    p = tmpdir.join('export')
    p.write(buku.convert_bookmark_set(bms, export_type=export_type)['data'])
    res = list(getattr(buku, importer)(p.strpath, None))
    assert [x[:2] for x in res] == [  # (url, title)
        ('http://example.com', 'line one line two'),
        ('http://example.org', 'line one line two'),
        ('http://google.com', 'Google'),
    ]


def test_import_xbel_without_title():
    from bs4 import BeautifulSoup

    from buku import import_xbel

    xbel = ('<xbel version="1.0"><bookmark href="https://example.com/a"/>'
            '<bookmark href="https://example.com/b"><title>B</title></bookmark></xbel>')
    res = list(import_xbel(BeautifulSoup(xbel, 'html.parser'), False, None))
    assert [x[:2] for x in res] == [('https://example.com/a', None), ('https://example.com/b', 'B')]


def test_import_xbel_keeps_description():
    from bs4 import BeautifulSoup

    from buku import import_xbel

    xbel = ('<xbel version="1.0"><bookmark href="https://example.com/a">'
            '<title>A page</title><desc>note about a</desc></bookmark></xbel>')
    res = list(import_xbel(BeautifulSoup(xbel, "html.parser"), False, None))
    assert res[0][3] == "note about a"


def test_convert_bookmark_set_html_escapes():
    from buku import convert_bookmark_set

    bms = [(1, "https://www.google.com/search?q=a&hl=en", "<input>: A & B", ",html,", 'Use "open"', 0)]
    res = convert_bookmark_set(bms, export_type="html")

    assert 'HREF="https://www.google.com/search?q=a&hl=en"' in res["data"]
    assert ">&lt;input&gt;: A &amp; B</A>" in res["data"]
    assert "<DD>Use &quot;open&quot;" in res["data"]


def test_convert_bookmark_set_rss_is_valid_xml():
    import xml.etree.ElementTree as ET
    from buku import convert_bookmark_set

    bms = [(1, "https://example.com/a?x=1&y=2", "<input>: A & B", ",html,", "note", 0)]
    feed = ET.fromstring(convert_bookmark_set(bms, export_type="rss")["data"])

    ns = {"a": "http://www.w3.org/2005/Atom"}
    assert feed.find("a:entry/a:title", ns).text == "<input>: A & B"


@pytest.mark.parametrize(
    "tags,data",
    [
        [",", "\n"],
        [",tag1,tag2,", " :tag1:tag2:\n"],
        [",word1 word2,", " :word1_word2:\n"],
        [",word1:word2,", " :word1_word2:\n"],
        [',##tag##,%%tag%%,', ' :##tag##:%%tag%%:\n'],
        [',$$tag$$,!!tag!!,', ' :_tag_:\n'],
        [",home / personal,", " :home_personal:\n"],
        [',café,ünï,', ' :café:ünï:\n'],               # Latin letters with diacritics (Ll)
        [',кот,пёс,', ' :кот:пёс:\n'],                 # Cyrillic letters (Ll)
        [',日本語,タグ,', ' :タグ:日本語:\n'],         # CJK letters (Lo)
        [',m²,②,work,', ' :_:m_:work:\n'],             # superscript & circled digits (No -> '_')
        [',item５,', ' :item５:\n'],                   # fullwidth decimal digit (Nd)
        [',partⅻ,', ' :partⅻ:\n'],                     # Roman numeral letter number (Nl)
        [',а\u0301,', ' :а\u0301:\n'],                 # combining acute accent (Mn)
    ],
)
def test_convert_tags_to_org_mode_tags(tags, data):
    from buku import convert_tags_to_org_mode_tags

    res = convert_tags_to_org_mode_tags(tags)
    assert res == data


def test_org_export_import_keeps_unicode_tags(tmpdir):
    from buku import convert_bookmark_set, import_org

    bms = [(1, 'http://example.com', 'Example', ',café,кот,item５,m²,work,#tag,%pct,', '', 0)]
    p = tmpdir.join('roundtrip.org')
    p.write(convert_bookmark_set(bms, export_type='org')['data'])
    res = list(import_org(p.strpath, None))
    assert res[0][:3] == ('http://example.com', 'Example', ',#tag,%pct,café,item５,m_,work,кот,')


@pytest.mark.parametrize('charset', ['ISO-8859-1', 'UTF-8'])
@pytest.mark.parametrize('mode', ['charset', 'content', 'header'])
def test_get_data_from_page(charset, mode):
    from urllib3.response import HTTPResponse
    from buku import get_data_from_page
    title = 'Répertoire des articles relatifs à l\'Asiminier - Asimina triloba (L.) Dunal (site Les Fruitiers Rares)'
    headers = (None if mode != 'header' else {'Content-Type': f'text/html; charset={charset}'})
    meta = {
        'charset': f'\n<meta charset="{charset}"/>',
        'content': f'\n<meta http-equiv="content-type" content="text/html; charset={charset}"/>',
    }.get(mode, '')
    keywords = '<meta name="keywords" content="foo, bar   baz, quux"/>'
    body = f'<html>\n\n<head>{meta}\n{keywords}\n<title>{title}</title>\n</head>\n<body></body>\n\n</html>\n'
    resp = HTTPResponse(body.encode(charset), headers)
    parsed_title, desc, tags = get_data_from_page(resp)
    assert (parsed_title, tags) == (title, "foo,bar baz,quux")


@pytest.mark.parametrize('tokens, kwargs, expected', [
    (None, {}, None),
    ('404', {}, {404}),
    ('403,404', {}, {403, 404}),
    ({'400', '500'}, {}, {400, 500}),
    (('400-404', '500'), {}, {400, 401, 402, 403, 404, 500}),
    (['400-404', '500'], {'valid': lambda x: x in range(400, 600)}, {400, 401, 402, 403, 404, 500}),
    (['400-404', '300'], {'valid': lambda x: x in range(400, 600)}, ValueError('Not a valid range')),
    ('-3', {}, {-3}),
    ('-3', {'maxidx': 10}, {8, 9, 10}),
    ('-30', {'maxidx': 3}, {1, 2, 3}),
    ('10-3', {'maxidx': 5}, {3, 4, 5}),
])
def test_parse_range(tokens, kwargs, expected):
    if not isinstance(expected, Exception):
        assert parse_range(tokens, **kwargs) == expected
    else:
        try:
            parse_range(tokens, **kwargs)
            assert False, 'error expected'
        except Exception as e:
            assert type(e) is type(expected)
            assert str(e) == str(expected)


def test_split_by_marker():
    search_string = (' global substring  .title substring :url substring :https '
                     '> description substring #partial,tags: #,exact,tags, *another global substring ')
    assert split_by_marker(search_string) == [
        ' global substring', '.title substring', ':url substring', ':https',
        '> description substring', '#partial,tags:', '#,exact,tags,', '*another global substring ',
    ]


def test_SortKey():
    assert repr(SortKey('foo', ascending=True)) == "+'foo'"
    assert repr(SortKey('bar', ascending=False)) == "-'bar'"
    assert SortKey('foo', ascending=True) > SortKey('bar', ascending=True)
    assert not SortKey('foo', ascending=True) > SortKey('foo', ascending=True)  # pylint: disable=unnecessary-negation
    assert not SortKey('foo', ascending=True) < SortKey('foo', ascending=True)  # pylint: disable=unnecessary-negation
    assert not SortKey('foo', ascending=True) < SortKey('bar', ascending=True)  # pylint: disable=unnecessary-negation
    assert SortKey('foo', ascending=False) < SortKey('bar', ascending=False)
    assert not SortKey('foo', ascending=False) < SortKey('foo', ascending=False)  # pylint: disable=unnecessary-negation
    assert not SortKey('foo', ascending=False) > SortKey('foo', ascending=False)  # pylint: disable=unnecessary-negation
    assert not SortKey('foo', ascending=False) > SortKey('bar', ascending=False)  # pylint: disable=unnecessary-negation

    custom_order = lambda s: (SortKey(len(s), ascending=False), SortKey(s, ascending=True))
    assert sorted(['foo', 'bar', 'baz', 'quux'], key=custom_order) == ['quux', 'bar', 'baz', 'foo']


@pytest.mark.parametrize('with_bdb', [True, False])
@pytest.mark.parametrize('current', ['bar.db', 'bar', None])  # only 'bar.db' should match
@pytest.mark.parametrize('dir', ['/foo/bar/baz', None])
@mock.patch('os.path.isfile', side_effect=lambda s: not s.endswith('/poorly-named-directory.db'))
@mock.patch('os.listdir', return_value=('foo.db', 'bar.db', 'baz.ini', 'qux', 'quux.db', 'poorly-named-directory.db'))
@mock.patch('buku.BukuDb.get_default_dbdir', return_value='/default/dbdir/path')
def test_dbs_list(_default_dbdir, _listdir, _is_file, with_bdb, dir, current):
    _current, _dir = current, dir or _default_dbdir.return_value
    valid_dbs = sorted(['foo', 'bar', 'quux'])  # ignoring files without .db extension
    wrap = mock.Mock()
    wrap.attach_mock(_listdir, 'os.listdir')
    wrap.attach_mock(_default_dbdir, 'BukuDb.get_default_dbdir')
    bdb = None if not with_bdb else mock.NonCallableMock()
    if with_bdb:
        bdb.db_dir_and_file = ('/custom/location/', 'foo.db')
        if not dir:
            _dir, _current = bdb.db_dir_and_file
    expected = [DbFile(dir=_dir, name=s, file=f'{s}.db', is_current=_current == f'{s}.db') for s in valid_dbs]
    assert dbs_list(dir=dir, current=current, bdb=bdb) == expected
    assert wrap.mock_calls == ([] if dir or bdb else [mock.call.BukuDb.get_default_dbdir()]) + [mock.call.os.listdir(_dir)]
