import unittest
from unittest.mock import patch

from PIL import ImageDraw

from atelje_service_detail import presentation, render


class ServiceDetailsTest(unittest.TestCase):
    def test_spend_precedes_balance_and_zero_is_a_reading(self):
        for spend, expected in ((0, '$0.00'), (4.25, '$4.25')):
            row = {'state':'snapshot', 'metrics':{'used':spend, 'purchased':30, 'balance':30-spend}}
            label, value, numeric, note, facts = presentation(5,row)
            self.assertEqual((label,value,numeric,note), ('Total spent',expected,True,'Account snapshot'))
            self.assertEqual(dict(facts)['Purchased'], '$30.00')
            self.assertEqual(dict(facts)['Credit balance'], f'${30-spend:.2f}')

    def test_sparse_balance_never_turns_into_spend(self):
        row = {'state':'fresh','metrics':{'balance':25.75}}
        self.assertEqual(presentation(5,row),('Credit balance','$25.75',True,'Total spend unavailable',[]))
        empty = presentation(5,{'state':'unconfigured','metrics':{}})
        self.assertFalse(empty[2])
        self.assertEqual(empty[4],[])

    def test_period_reporting_and_elevenlabs_reset(self):
        import calendar
        start = calendar.timegm((2026,11,1,0,0,0))
        end = calendar.timegm((2026,11,27,9,0,0))
        row = {'state':'fresh', 'metrics':{'period_start':start, 'period_end':end, 'spend':1.42}}
        for index in (3,4):
            title, value, _, _, facts = presentation(index,row)
            self.assertIn('API spend', title)
            self.assertEqual(value,'$1.42')
            self.assertEqual(dict(facts),{'Billing period':'November 2026','Report through':'27 Nov 09:00 UTC'})
        row = {'state':'stale','metrics':{'used':1200,'limit':10000,'remaining':8800,'reset_at':end}}
        title, value, _, note, facts = presentation(8,row)
        self.assertEqual((title,value,note),('Credits used','1,200','Last known reading'))
        self.assertEqual(dict(facts),{'Allowance':'10,000','Credits left':'8,800','Next reset':'27 Nov 10:00 CET'})
        self.assertEqual(presentation(7,{'state':'fresh','metrics':{'transfer_gb':.002}})[1],'<0.01 GB')

    def test_specific_missing_access_and_no_unknown_columns(self):
        cases = ((3,'unconfigured','Connect API billing'),(4,'unconfigured','Connect API billing'),
                 (6,'permission_required','Billing access needed'),(7,'report_unavailable','Report unavailable'),
                 (8,'user_read_required','Enable User Read'),(8,'unauthorized','Account access needed'))
        for index, state, expected in cases:
            _, headline, numeric, explanation, facts = presentation(index,{'state':state,'metrics':{}})
            self.assertEqual(headline,expected)
            self.assertFalse(numeric)
            self.assertTrue(explanation)
            self.assertFalse(facts)

    def test_both_themes_keep_readings_inside_the_panel(self):
        def header(page,title,snapshot,back):
            self.assertFalse(snapshot)
            self.assertEqual(back,'Home')
            return ImageDraw.Draw(page)
        metrics = dict(spend=1234567.89, used=1234567890, purchased=1234567890, balance=0,
                       used_minutes=1234567, net_cost_usd=12345.67, transfer_gb=123456.78,
                       limit=999999999999, remaining=998765432109, reset_at=1795741200,
                       period_start=1793491200, period_end=1795741200)
        original = ImageDraw.ImageDraw.text
        def capture(draw,xy,value,*args,**kwargs):
            box = draw.textbbox(xy,value,font=kwargs['font'],anchor=kwargs['anchor'])
            self.assertGreaterEqual(min(box[:2]),0)
            self.assertLessEqual(box[2],1024)
            self.assertLessEqual(box[3],600)
            self.assertNotEqual(value,'—')
            return original(draw,xy,value,*args,**kwargs)
        with patch.object(ImageDraw.ImageDraw,'text',capture):
            for index in range(3,9):
                for light in (False,True):
                    page = render(1795741200,index,{'state':'fresh','observed_at':1795741200,
                                                   'metrics':metrics},light,header)
                    self.assertEqual(page.size,(1024,600))


if __name__ == '__main__':
    unittest.main()
