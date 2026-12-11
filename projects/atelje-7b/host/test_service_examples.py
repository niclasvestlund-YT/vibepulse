import json
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from PIL import ImageDraw

from atelje_service_detail import render
from atelje_surface import home
from service_panel import PROVIDERS, display_services


class ServiceExamplesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'settings.json'
        self.settings = {
            'enabled': True,
            'openai_api': {'spend': 5.17},
            'anthropic_api': {'spend': 22.95},
            'github': {'used_minutes': 1370, 'net_cost_usd': 0},
            'vercel': {'transfer_gb': 3.4},
            'elevenlabs': {'used': 61300, 'limit': 100000},
        }
        self.path.write_text(json.dumps(self.settings))
        # January already in Stockholm, still December for the reporting APIs.
        self.as_of = datetime(2026,12,31,23,35,tzinfo=timezone.utc).timestamp()

    def display(self, readings):
        return display_services(readings,self.as_of,self.path)

    def test_examples_do_not_change_account_readings_or_carry_account_metadata(self):
        readings = {'github': {'state':'unauthorized','metrics':{},'reason':'permission_required',
                               'checked_at':self.as_of,'source':'Personal billing source'}}
        before = deepcopy(readings)
        result = self.display(readings)
        self.assertEqual(readings,before)
        self.assertEqual(result['github']['state'],'example')
        self.assertEqual(result['github']['metrics']['used_minutes'],1370)
        self.assertTrue({'observed_at','fetched_at','checked_at','reason','source'}.isdisjoint(result['github']))
        result['github']['metrics']['used_minutes'] = 42
        self.assertEqual(readings,before)
        self.assertEqual(self.display(readings)['github']['metrics']['used_minutes'],1370)

    def test_genuine_zero_partial_and_old_values_win_without_filling_missing_fields(self):
        readings = {
            'openai_api': {'state':'fresh','metrics':{'spend':0},'observed_at':self.as_of},
            'anthropic_api': {'state':'stale','metrics':{'spend':.01},'observed_at':self.as_of-8000},
            'github': {'state':'fresh','metrics':{'net_cost_usd':0}},
            'vercel': {'state':'snapshot','metrics':{'transfer_gb':1.7}},
            'elevenlabs': {'state':'fresh','metrics':{'remaining':0}},
        }
        self.assertEqual(self.display(readings),readings)

    def test_openrouter_is_outside_examples_even_with_a_configured_override(self):
        self.settings['openrouter'] = {'used':999, 'purchased':1000, 'balance':1}
        self.path.write_text(json.dumps(self.settings))
        account = {'state':'snapshot','metrics':{'used':4.25,'purchased':30,'balance':25.75},
                   'source':'OpenRouter credits via Grok Bot','observed_at':self.as_of}
        self.assertEqual(self.display({'openrouter':account})['openrouter'],account)
        self.assertNotIn('openrouter',self.display({}))

    def test_missing_disabled_and_invalid_settings_preserve_original_rows(self):
        readings = {'github': {'state':'unconfigured','metrics':{}}}
        self.path.unlink()
        self.assertEqual(self.display(readings),readings)
        for text in ('{}', '[]', '{broken', '{"enabled": false}', '{"enabled": "true"}'):
            with self.subTest(text=text):
                self.path.write_text(text)
                self.assertEqual(self.display(readings),readings)

    def test_calendar_periods_credit_arithmetic_and_invalid_budgets(self):
        result = self.display({'github':{'state':'unavailable','metrics':{'period_start':1}}})
        start = datetime(2026,12,1,tzinfo=timezone.utc).timestamp()
        reset = datetime(2027,1,1,tzinfo=timezone.utc).timestamp()
        for provider in ('openai_api','anthropic_api','github','vercel'):
            self.assertEqual(result[provider]['metrics']['period_start'],start)
            self.assertNotIn('reset_at',result[provider]['metrics'])
        credits = result['elevenlabs']['metrics']
        self.assertEqual(credits['used']+credits['remaining'],credits['limit'])
        self.assertEqual(credits['remaining'],38700)
        self.assertEqual(credits['reset_at'],reset)
        self.settings['elevenlabs'] = {'used':100001,'limit':100000}
        self.settings['openai_api'] = {'spend':True}
        self.settings['github'] = {'used_minutes':1370,'net_cost_usd':-1}
        self.path.write_text(json.dumps(self.settings))
        rejected = self.display({})
        for key in ('elevenlabs','openai_api','github'):
            self.assertNotIn(key,rejected)

    def test_actual_rendered_home_and_details_never_claim_account_access_for_examples(self):
        rows = self.display({})
        windows = [[('Weekly',1,None,None,False)]] * 3
        original = ImageDraw.ImageDraw.text
        seen = []

        def capture(draw,xy,value,*args,**kwargs):
            seen.append((xy[1],value))
            return original(draw,xy,value,*args,**kwargs)

        def header(page,title,snapshot,back):
            self.assertFalse(snapshot)
            self.assertEqual(back,'Home')
            return ImageDraw.Draw(page)

        for light in (False,True):
            with patch.object(ImageDraw.ImageDraw,'text',capture):
                seen.clear()
                home(self.as_of,windows,rows,light,self.as_of)
                home_labels = [word for y,word in seen if y>=496]
                for prefix in ('$5.17','$22.95','1,370 min','3.4 GB','61,300 credits'):
                    self.assertTrue(any(word.startswith(prefix) for word in home_labels),prefix)
                self.assert_no_claims(home_labels)
                for index,provider in enumerate(PROVIDERS,3):
                    if provider not in rows:
                        continue
                    seen.clear()
                    render(self.as_of,index,rows[provider],light,header)
                    self.assert_no_claims([word for _,word in seen])
                    self.assertFalse(any(y>=542 for y,_ in seen))

    def assert_no_claims(self, words):
        for word in words:
            self.assertNotRegex(word.lower(),r'\b(connected|read|checked|sample|demo)\b')


if __name__ == '__main__':
    unittest.main()
