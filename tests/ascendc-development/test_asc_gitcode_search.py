#!/usr/bin/env python3
"""Offline tests for static documentation discovery, matching and fetch failures."""
import io
import json
from pathlib import Path
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[2] / 'plugins/ascendc-development/skills/ascendc-docs-search/scripts'
sys.path.insert(0, str(SCRIPTS))
import search_asc_gitcode as SITE
import search_ascend_docs as COMMUNITY


class GitcodeDocsTest(unittest.TestCase):
    def test_discovers_asset_and_decodes_site_data_without_running_javascript(self):
        config = {'themeConfig': {'sidebar': {}, 'documentationBuild': {'version': 'master'}}}
        metadata = 'window.__VP_SITE_DATA__=JSON.parse(' + json.dumps(json.dumps(config)) + ');'
        with mock.patch.object(SITE, 'get', side_effect=[
            (b'<script src="/assets/chunks/metadata.new.js"></script>', 'utf-8', SITE.BASE_URL),
            (metadata.encode(), 'utf-8', SITE.BASE_URL),
        ]) as getter:
            self.assertEqual(SITE.load_site_data(1), config['themeConfig'])
        self.assertEqual(getter.call_args_list[1].args[0], SITE.BASE_URL + '/assets/chunks/metadata.new.js')

    def test_architecture_leaves_precede_navigation_and_deprecated_pages(self):
        config = {'documentationBuild': {'version': 'master', 'commit': 'abc'}, 'sidebar': {'/api/': [
            {'text': 'asc_copy_gm2ub', 'link': '/api/asc_copy_gm2ub/asc_copy_gm2ub'},
            {'items': [
                {'text': 'asc_copy_gm2ub 3510', 'link': '/api/asc_copy_gm2ub_arch_3510'},
                {'text': 'asc_copy_gm2ub 2201', 'link': '/api/asc_copy_gm2ub_arch_2201'},
            ]},
            {'text': 'asc_copy_gm2ub old', 'link': '/api/deprecated/asc_copy_gm2ub'},
            {'text': 'DataCopy', 'link': '/api/DataCopy_GMAndUB_continuous'},
        ]}}
        with mock.patch.object(SITE, 'load_site_data', return_value=config):
            results = SITE.search_documents('asc_copy_gm2ub', max_results=2, timeout=1)
            case_result = SITE.search_documents('DataCopy', max_results=1, timeout=1)[0]
            missing = SITE.search_documents('unknown_symbol', max_results=2, timeout=1)
        self.assertEqual([r['url'].rsplit('/', 1)[1] for r in results],
                         ['asc_copy_gm2ub_arch_2201.html', 'asc_copy_gm2ub_arch_3510.html'])
        self.assertEqual(results[0]['build']['version'], 'master')
        self.assertIn('DataCopy_GMAndUB_continuous', case_result['url'])
        self.assertEqual(missing, [])

    def test_redirect_rejects_external_host(self):
        with self.assertRaises(COMMUNITY.DocsSearchError):
            SITE.SiteRedirectHandler().redirect_request(
                SITE.Request(SITE.BASE_URL), None, 302, 'Found', {}, 'https://example.com/evil')
        for url in ['http://asc.gitcode.com/a', 'https://user@asc.gitcode.com/a', 'https://asc.gitcode.com:444/a']:
            with self.subTest(url=url), self.assertRaises(COMMUNITY.DocsSearchError):
                SITE.safe_url(url)

    def test_partial_fetch_keeps_successful_document_and_reports_failure(self):
        results = [{'title': 'API', 'url': SITE.BASE_URL + '/api/one.html'},
                   {'title': 'API', 'url': SITE.BASE_URL + '/api/two.html'}]
        stdout = io.StringIO()
        with mock.patch.object(SITE, 'search_documents', return_value=results), mock.patch.object(
            SITE, 'get', side_effect=[COMMUNITY.DocsSearchError('unavailable'),
                                     (b'<main><pre>void API();</pre></main>', 'utf-8', results[1]['url'])]
        ), redirect_stdout(stdout):
            code = SITE.main(['API', '--fetch'])
        output = json.loads(stdout.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual(output['fetch_error_count'], 1)
        self.assertTrue(output['results'][1]['document']['keyword_found'])
        self.assertEqual(output['results'][1]['document']['matching_code_blocks'], ['void API();'])

    def test_community_waf_page_is_a_fetch_error_even_with_http_200(self):
        result = {'title': 'API', 'url': COMMUNITY.DOCUMENT_URL}
        html = b'<meta http-equiv="Server" content="HuaweiCloudWAF"><h1>Please Enable JavaScript and Cookie.</h1>'
        with mock.patch.object(COMMUNITY, '_get', return_value=(html, 'utf-8', result['url'])):
            with self.assertRaisesRegex(COMMUNITY.DocsSearchError, 'WAF'):
                COMMUNITY.fetch_document(result, 'API', timeout=1, full_content=False)

    def test_community_navigation_expands_release_matched_architecture_children(self):
        base = 'https://www.hiascend.com/document/detail/zh/920/API/asc_copy_gm2ub/'
        records = [{'docTitle': 'asc_copy_gm2ub', 'version': '9.2.0', 'docUrl': base + 'asc_copy_gm2ub.md',
                    'docContent': f'[2201]({base}asc_copy_gm2ub_arch_2201.md)\n[3510]({base}asc_copy_gm2ub_arch_3510.md)'}]
        payload = json.dumps({'code': 200, 'data': {'data': records}}).encode()
        with mock.patch.object(COMMUNITY, '_initialize_search_session', return_value='token'), mock.patch.object(
            COMMUNITY, '_search_request', return_value=(payload, 'utf-8', COMMUNITY.SEARCH_URL, None)
        ):
            results = COMMUNITY.search_documents('asc_copy_gm2ub', lang='zh', doc_type='API', page=1,
                                                 max_results=5, version='9.2', timeout=1)
        self.assertEqual(len(results), 2)
        self.assertTrue(results[1]['url'].endswith('arch_3510.md'))
        self.assertEqual(results[1]['version'], '9.2.0')
        self.assertEqual(results[1]['navigation_url'], records[0]['docUrl'])


if __name__ == '__main__':
    unittest.main()
