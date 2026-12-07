#!/usr/bin/env python3
"""Render the chart and run cache outage regressions with varnishtest.

Requires helm and Docker. Run from any directory: python3 tests/varnish/run.py
Override VARNISH_IMAGE to test another Varnish release.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap

ROOT = Path(__file__).resolve().parents[2]
rendered = subprocess.check_output([
    'helm', 'template', 'test', str(ROOT / 'charts/wikibase'),
    '--set', 'global.baseDomain=example.test', '--set', 'varnish.enabled=true',
    '--set', 'apache.port=8080', '--show-only', 'templates/varnish.yaml',
], text=True)
vcl = textwrap.dedent(rendered.split('vclConfig: |\n', 1)[1].split('\n      resources:', 1)[0])
vcl = vcl.replace('"test"', '"${s1_addr}"').replace('"8080"', '"${s1_port}"')


def request(body, headers=''):
    return '''client c1 {
    txreq %s
    rxresp
    expect resp.status == 200
    expect resp.body == "%s"
} -run
''' % (headers, body)


def scenario(name, server, clients):
    return ('varnishtest "%s"\nserver s1 {\n%s\n} -start\n' % (name, server)
            + 'varnish v1 -vcl {\n' + vcl + '\n} -start\n'
            + clients + '\nserver s1 -wait\n')

cases = {}
for failure, response in [('http-error', 'txresp -status 503 -body "unavailable"'),
                          ('connection-failure', 'close')]:
    server = '''rxreq
    txresp -hdr "Cache-Control: public, max-age=1" -hdr "Connection: close" -body "cached"
    close
    accept
    rxreq
    %s
    accept
    rxreq
    txresp -hdr "Cache-Control: public, max-age=60" -body "recovered"
''' % (response + ('\n    close' if failure == 'http-error' else ''))
    clients = (request('cached') + 'delay 12\n' + request('cached')
               + 'delay 0.5\n' + request('cached') + 'delay 0.5\n' + request('recovered'))
    cases[failure] = scenario(failure, server, clients)

for name, header in [('private', 'Cache-Control: private, max-age=60'),
                     ('no-store', 'Cache-Control: no-store, max-age=60'),
                     ('no-cache', 'Cache-Control: no-cache, max-age=60'),
                     ('set-cookie', 'Set-Cookie: session=secret')]:
    server = ('rxreq\n txresp -hdr "%s" -body "first"\n'
              'rxreq\n txresp -hdr "%s" -body "second"\n') % (header, header)
    cases[name] = scenario(name, server, request('first') + request('second'))

for name, headers in [('authorization', '-hdr "Authorization: Bearer test"'),
                      ('login-cookie', '-hdr "Cookie: my_wikiUserID=123"'),
                      ('post', '-req POST')]:
    server = '''rxreq
    txresp -hdr "Cache-Control: public, max-age=60" -body "first"
    rxreq
    txresp -hdr "Cache-Control: public, max-age=60" -body "second"
'''
    cases[name] = scenario(name, server, request('first', headers) + request('second', headers))

# Anonymous entity/article views: MediaWiki sends s-maxage together with a
# Set-Cookie, so the cookie must be dropped for the response to be cached at all.
# The negative cases below are the important ones: a response the backend marked
# private, no-cache or no-store must never be cached just because it is a /wiki/
# URL, and neither must a login page that is legitimately setting a session.
SC = '-hdr "Set-Cookie: session=secret"'
SMAXAGE = 'Cache-Control: s-maxage=30, must-revalidate, max-age=0'


def two_hits(header):
    return ('rxreq\n    txresp -hdr "%s" %s -body "first"\n'
            'rxreq\n    txresp -hdr "%s" %s -body "second"\n'
            % (header, SC, header, SC))


def url_request(body, url):
    return ('client c1 {\n    txreq -url "%s"\n    rxresp\n'
            '    expect resp.status == 200\n    expect resp.body == "%s"\n} -run\n'
            % (url, body))


# Cacheable: the cookie is dropped, so the second request is served from cache
# and the backend (scripted for exactly one request) is never asked again.
cases['wiki-set-cookie-cached'] = scenario(
    'wiki-set-cookie-cached',
    'rxreq\n    txresp -hdr "%s" %s -body "first"\n' % (SMAXAGE, SC),
    url_request('first', '/wiki/Item:Q1') + url_request('first', '/wiki/Item:Q1'))

# The stripped Set-Cookie must not reach the client either.
cases['wiki-set-cookie-stripped'] = scenario(
    'wiki-set-cookie-stripped',
    'rxreq\n    txresp -hdr "%s" %s -body "first"\n' % (SMAXAGE, SC),
    'client c1 {\n    txreq -url "/wiki/Item:Q1"\n    rxresp\n'
    '    expect resp.status == 200\n    expect resp.http.set-cookie == <undef>\n} -run\n')

# Not cacheable: the backend explicitly forbids it, even on a /wiki/ URL.
for _name, _header in [('wiki-private', 'Cache-Control: private, must-revalidate, max-age=0'),
                       ('wiki-no-store', 'Cache-Control: no-store, max-age=60'),
                       ('wiki-no-cache', 'Cache-Control: no-cache, max-age=60')]:
    cases[_name] = scenario(_name, two_hits(_header),
                            url_request('first', '/wiki/Item:Q1')
                            + url_request('second', '/wiki/Item:Q1'))

# Not cacheable: a login page setting a real session must keep its cookie.
cases['wiki-login-not-cached'] = scenario(
    'wiki-login-not-cached', two_hits('Cache-Control: s-maxage=30'),
    url_request('first', '/wiki/Special:UserLogin?returnto=Item:Q1')
    + url_request('second', '/wiki/Special:UserLogin?returnto=Item:Q1'))

# Entity redirects are cached beyond the backend's own short s-maxage, so the
# backend is asked once for two requests.
cases['entity-redirect-cached'] = scenario(
    'entity-redirect-cached',
    'rxreq\n    txresp -status 301 -hdr "Location: /wiki/Item:Q1" '
    '-hdr "Cache-Control: s-maxage=30" %s -body "moved"\n' % SC,
    'client c1 {\n    txreq -url "/entity/Q1"\n    rxresp\n'
    '    expect resp.status == 301\n} -run\n\n'
    'client c1 {\n    txreq -url "/entity/Q1"\n    rxresp\n'
    '    expect resp.status == 301\n} -run\n')

# Expensive uncacheable URLs are refused for anonymous users before MediaWiki is
# reached at all; the scripted backend expects no request.
for _name, _url in [('block-history', '/w/index.php?action=history&title=Item:Q1'),
                    ('block-whatlinkshere', '/wiki/Special:WhatLinksHere/Item:Q1'),
                    ('block-exportrdf', '/wiki/Special:ExportRDF/Item:Q1'),
                    ('block-oldid', '/w/index.php?oldid=123&title=Item%3AQ1'),
                    ('block-diff', '/w/index.php?diff=prev&oldid=123&title=Item%3AQ1'),
                    ('block-direction', '/w/index.php?direction=prev&oldid=123&title=Item%3AQ1'),
                    ('block-oldid-wiki', '/wiki/Item:Q1?oldid=123'),
                    ('block-search-offset', '/w/index.php?offset=40&search=a&title=Special%3ASearch'),
                    ('block-search-offset-last', '/w/index.php?search=a&offset=100'),
                    ('block-search-offset-zeros', '/w/index.php?search=a&offset=0040'),
                    ('block-search-limit', '/wiki/Special:Search?search=a&limit=500')]:
    # Pages already blocked for anonymous users must stay unreachable: the new
    # cacheability rule below must never let one through to the backend.
    # No "server s1 -wait" here: the backend is deliberately never contacted, so
    # waiting for it to finish a request would hang. s1 exists only to supply the
    # ${s1_addr}/${s1_port} macros the backend definitions need.
    cases[_name] = ('varnishtest "%s"\nserver s1 {\n} -start\n' % _name
                    + 'varnish v1 -vcl {\n' + vcl + '\n} -start\n'
                    + 'client c1 {\n    txreq -url "%s"\n    rxresp\n'
                      '    expect resp.status == 403\n} -run\n' % _url)


# The first two result pages stay open to anonymous users, and the deep-page
# rule must not touch the API.
for _name, _url in [('search-first-page', '/w/index.php?search=a&title=Special%3ASearch'),
                    ('search-second-page', '/w/index.php?offset=20&limit=20&search=a'),
                    ('search-offset-39', '/wiki/Special:Search?search=a&offset=39'),
                    ('api-deep-offset', '/w/api.php?action=query&list=search&srsearch=a&offset=100&limit=500'),
                    ('api-search-term', '/w/api.php?action=opensearch&search=Special:Search&limit=100'),
                    ('rest-search-term', '/w/rest.php/v1/search/page?q=Special:Search&limit=100')]:
    cases[_name] = scenario(_name, 'rxreq\n    txresp -body "first"\n',
                            url_request('first', _url))

# MediaWiki purges $wgInternalServer URLs, so a PURGE arrives with the internal
# host (Host: wikibase), while readers' pages are cached under the public host.
# The purge must still remove the cached page.
_get = ('client c1 {\n    txreq -url "/wiki/Item:Q1" -hdr "Host: example.test"\n'
        '    rxresp\n    expect resp.body == "%s"\n} -run\n')
cases['purge-internal-host'] = scenario(
    'purge-internal-host',
    'rxreq\n    txresp -hdr "Cache-Control: public, max-age=60" -body "old"\n'
    'rxreq\n    txresp -hdr "Cache-Control: public, max-age=60" -body "new"\n',
    _get % 'old' + _get % 'old'
    + 'client c1 {\n    txreq -req PURGE -url "/wiki/Item:Q1" -hdr "Host: wikibase"\n'
      '    rxresp\n    expect resp.status == 200\n} -run\n'
    + _get % 'new')

cases['search-deep-logged-in'] = scenario(
    'search-deep-logged-in', 'rxreq\n    txresp -body "first"\n',
    'client c1 {\n    txreq -url "/w/index.php?search=a&offset=100" '
    '-hdr "Cookie: my_wikiUserID=123"\n    rxresp\n'
    '    expect resp.status == 200\n} -run\n')


# The VCL tests above exercise cache behaviour, but nothing checked how varnishd
# itself is launched. The storage flag was once passed as a VARNISH_SIZE
# environment variable, which the chart's explicit command silently ignores, and
# varnishd quietly fell back to its ~100 MB default. Assert the rendered
# manifest really carries the size we asked for.
def check_rendered_manifest():
    manifest = subprocess.check_output([
        'helm', 'template', 'test', str(ROOT / 'charts/wikibase'),
        '--set', 'global.baseDomain=example.test', '--set', 'varnish.enabled=true',
        '--set', 'apache.port=8080', '--set', 'varnish.cacheSize=7g',
        '--set', 'varnish.transientSize=123m',
        '--show-only', 'templates/varnish.yaml',
    ], text=True)
    # Comments legitimately mention VARNISH_SIZE, so only look at real YAML.
    body = '\n'.join(l for l in manifest.splitlines() if not l.lstrip().startswith('#'))
    failures = []
    if 'malloc,7g' not in body:
        failures.append('varnish.cacheSize is not passed to varnishd as "-s malloc,<size>"')
    if 'Transient=malloc,123m' not in body:
        failures.append('varnish.transientSize is not passed to varnishd as "-s Transient=malloc,<size>"')
    if 'VARNISH_SIZE' in body:
        failures.append('VARNISH_SIZE is set but the explicit varnishd command ignores it')
    if failures:
        for f in failures:
            print('MANIFEST CHECK FAILED: ' + f)
        raise SystemExit(1)
    print('#    top  TEST rendered-manifest-storage passed')


check_rendered_manifest()

with tempfile.TemporaryDirectory(prefix='varnish-grace-') as tmp:
    for name, test in cases.items():
        Path(tmp, name + '.vtc').write_text(test)
    subprocess.run([
        'docker', 'run', '--rm', '-v', tmp + ':/tests:ro',
        '--entrypoint', 'varnishtest', os.environ.get('VARNISH_IMAGE', 'varnish:7.5.0'),
        '-j', '1', *['/tests/' + name + '.vtc' for name in cases],
    ], check=True)
