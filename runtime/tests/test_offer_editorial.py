import copy,unittest
from hkipo.contracts import CORE_FIELDS
from hkipo.offer_editorial import apply_offer_editorial,SECTIONS,FIELDS

class OfferEditorialTests(unittest.TestCase):
    def bundle(self):
        blocks=[{'role':'hook','text':'一句行业看点。'}]
        for title in SECTIONS:
            blocks.append({'role':'heading','text':title})
            if title==SECTIONS[0]:blocks.append({'role':'paragraph','text':'示例科技股份有限公司成立于2011年，总部位于安徽合肥，主要提供芯片产品。'})
            if title==SECTIONS[1]:blocks.extend([{'role':'heading','text':'营收'},{'role':'paragraph','text':'2025年：1亿人民币'},{'role':'heading','text':'净亏损'},{'role':'paragraph','text':'2025年：亏损0.1亿'}])
            if title==SECTIONS[2]:
                values={'发行数量':'香港初始1万手','绿鞋':'有','基石':'无'}
                blocks.extend({'role':'field','text':k+'：'+values.get(k,'测试')} for k in FIELDS)
            if title==SECTIONS[3]:blocks.append({'role':'paragraph','text':'相比已上市同行龙头，采用同年度利润口径的市盈率较低，价格有折让，但业务规模仍有差距。'})
            if title==SECTIONS[4]:blocks.extend([
                {'role':'opinion','text':'1. 业务容易理解。'},
                {'role':'opinion','text':'2. 盈利质量仍需观察。'},
                {'role':'opinion','text':'3. 货量安排值得关注。'},
                {'role':'rating','text':'综合来看，增长值得留意，库存仍需消化，建议给个7分。'}])
        facts=[{'key':k,'status':'supported'} for k in CORE_FIELDS['offer']]
        next(f for f in facts if f['key']=='issuer_legal_name')['value']='示例科技股份有限公司'
        return {'kind':'offer','article':{'blocks':blocks},'facts':facts}
    def check(self,b):return apply_offer_editorial({'pass':True,'blocking':[]},b)
    def test_valid_structure_does_not_replace_fact_check(self):
        b=self.bundle();self.assertTrue(self.check(b)['pass'])
        result=apply_offer_editorial({'pass':False,'blocking':['bad source quote']},b)
        self.assertFalse(result['pass']);self.assertIn('bad source quote',result['blocking'])
    def test_unresolved_greenshoe_cannot_be_hidden(self):
        b=self.bundle();next(f for f in b['facts'] if f['key']=='over_allotment')['status']='unresolved';self.assertFalse(self.check(b)['pass'])
    def test_missing_fields_and_wrong_sponsor_title(self):
        b=self.bundle();b['article']['blocks']=[{**p,'text':p['text'].replace('保荐人：','独家保荐人：')} for p in b['article']['blocks'] if not p['text'].startswith('绿鞋：')]
        self.assertFalse(self.check(b)['pass'])
    def test_stock_only_quantity_or_collapsed_financials_rejected(self):
        b=self.bundle();b['article']['blocks']=[{**p,'text':'发行数量：100万股'} if p['text'].startswith('发行数量：') else p for p in b['article']['blocks']]
        self.assertFalse(self.check(b)['pass'])
        b=self.bundle();b['article']['blocks']=[p for p in b['article']['blocks'] if p['text']!='营收'];self.assertFalse(self.check(b)['pass'])

    def test_unverified_listing_and_unsupported_absence_blocked(self):
        b=self.bundle();next(f for f in b['facts'] if f['key']=='listing_date')['status']='unresolved'
        self.assertFalse(self.check(b)['pass'])
        b=self.bundle();f=next(f for f in b['facts'] if f['key']=='cornerstones');f.update(status='not_disclosed',basis='未检索到')
        self.assertFalse(self.check(b)['pass'])
    def test_extra_preface_not_hidden_as_disclaimer(self):
        b=self.bundle();b['article']['blocks'].insert(1,{'role':'disclaimer','text':'按历史时点记录。'})
        self.assertFalse(self.check(b)['pass'])

    def test_hook_is_one_sentence_and_at_most_45_characters(self):
        b=self.bundle()
        hook=b['article']['blocks'][0]
        for text in ('这是第一句。这是第二句。', '很'*45+'。'):
            with self.subTest(text=text):
                hook['text']=text
                self.assertTrue(any('hook must be one sentence' in issue for issue in self.check(b)['blocking']))
        hook['text']='产品能遮风挡雨，不知道上市抗寒能力怎么样。'
        self.assertTrue(self.check(b)['pass'])

    def test_valuation_cannot_be_replaced_with_growth_discussion(self):
        b=self.bundle()
        valuation=next(p for p in b['article']['blocks'] if '已上市同行龙头' in p['text'])
        valuation['text']='公司已有利润，旺季库存消化值得留意，不能直接把上半年利润翻倍。'
        self.assertTrue(any('listed-leader comparison' in issue for issue in self.check(b)['blocking']))

    def test_latin_valuation_metrics_can_touch_chinese_prose(self):
        b=self.bundle()
        valuation=next(p for p in b['article']['blocks'] if '已上市同行龙头' in p['text'])
        for metric in ('静态PE约7.7—9.4倍','PS约2倍','PB约1倍','静态pe约8倍'):
            with self.subTest(metric=metric):
                valuation['text']=f'以已上市同行龙头作参照，{metric}，不算贵。'
                result=self.check(b)
                self.assertTrue(result['pass'],result['blocking'])
        for metric in ('SCOPE','PSA','APB','PEERS'):
            with self.subTest(metric=metric):
                valuation['text']=f'以已上市同行龙头作参照，指标为{metric}，不算贵。'
                self.assertTrue(any('listed-leader comparison' in issue for issue in self.check(b)['blocking']))

    def test_rating_follows_numbered_summary_and_rejects_other_numbers(self):
        b=self.bundle()
        rating=next(p for p in b['article']['blocks'] if p['role']=='rating')
        for text in ('综合来看，给个17分。', '综合来看，给个10.5分。', '利润增长20%，给个7分。', '给个7分，也可以给个8分。'):
            with self.subTest(text=text):
                rating['text']=text
                self.assertFalse(self.check(b)['pass'])
        rating['text']='综合来看，赛道普通，盈利尚可，建议评分7.5/10。'
        self.assertTrue(self.check(b)['pass'])
        b['article']['blocks'].remove(rating)
        before=next(i for i,p in enumerate(b['article']['blocks']) if p['text'].startswith('3.'))
        b['article']['blocks'].insert(before,rating)
        self.assertTrue(any('must follow the numbered summary' in issue for issue in self.check(b)['blocking']))
    def test_public_rounding_keeps_full_internal_precision(self):
        b=self.bundle()
        next(p for p in b['article']['blocks'] if p['text']=='2025年：1亿人民币')['text']='2025年：7.96亿元人民币'
        b['facts'].append({'key':'financial.revenue.2025','status':'supported','value':'7.95504'})
        self.assertTrue(self.check(b)['pass'])
        next(p for p in b['article']['blocks'] if '7.96亿元' in p['text'])['text']='2025年：7.95504亿元人民币'
        self.assertFalse(self.check(b)['pass'])
    def test_internal_audit_chain_is_not_reader_prose(self):
        b=self.bundle();b['article']['blocks'].append({'role':'paragraph','text':'经PDF第282页逐页核验，状态not_disclosed。'})
        self.assertFalse(self.check(b)['pass'])
    def test_simple_greenshoe_does_not_require_routine_conditions_in_body(self):
        b=self.bundle()
        for p in b['article']['blocks']:
            if p['text'].startswith('绿鞋：'):p['text']='绿鞋：有'
            if p['text'].startswith('基石：'):p['text']='基石：无'
        self.assertTrue(self.check(b)['pass'])
    def test_author_currency_subheading_is_valid(self):
        b=self.bundle()
        next(p for p in b['article']['blocks'] if p['text']=='营收')['text']='营收（人民币）'
        self.assertTrue(self.check(b)['pass'])

    def test_basic_information_starts_with_legal_name_founding_year_and_headquarters(self):
        b=self.bundle()
        first=next(p for p in b['article']['blocks'] if p['text'].startswith('示例科技'))
        first['text']='示例科技股份有限公司2011年成立，总部位于安徽合肥，主要提供芯片产品。'
        self.assertTrue(self.check(b)['pass'])
        for text in ('公司主要提供芯片产品。',
                     '示例科技股份有限公司，总部位于安徽合肥，主要提供芯片产品。',
                     '示例科技股份有限公司成立于2011年，主要提供芯片产品。',
                     '示例科技股份有限公司主要提供芯片产品。成立于2011年，总部位于安徽合肥。'):
            with self.subTest(text=text):
                first['text']=text
                result=self.check(b)
                self.assertFalse(result['pass'])
                self.assertTrue(any('basic information' in issue for issue in result['blocking']))

    def test_legal_name_script_variants_are_left_to_independent_source_review(self):
        b=self.bundle()
        next(f for f in b['facts'] if f['key']=='issuer_legal_name')['value']='示例電子股份有限公司'
        first=next(p for p in b['article']['blocks'] if p['text'].startswith('示例科技'))
        first['text']='示例电子股份有限公司2011年成立，總部位於安徽合肥，主要提供芯片產品。'
        self.assertTrue(self.check(b)['pass'])

    def test_issuance_fields_have_no_sentence_period_and_keep_decimal_values(self):
        b=self.bundle()
        entry=next(p for p in b['article']['blocks'] if p['text'].startswith('入场费：'))
        entry['text']='入场费：3535.30港元'
        self.assertTrue(self.check(b)['pass'])
        for value in ('入场费：3535.30港元。','入场费：3535.30港元.'):
            with self.subTest(value=value):
                entry['text']=value
                self.assertTrue(any('sentence period' in issue for issue in self.check(b)['blocking']))

    def test_verified_yes_no_rows_are_compact_but_disclosure_gaps_stay_honest(self):
        b=self.bundle()
        shoe=next(p for p in b['article']['blocks'] if p['text'].startswith('绿鞋：'))
        shoe['text']='绿鞋：有，最多15%，可酌情行使'
        self.assertFalse(self.check(b)['pass'])
        shoe['text']='绿鞋：招股书未披露'
        fact=next(f for f in b['facts'] if f['key']=='over_allotment')
        fact.update(status='not_disclosed',basis='完整原文范围内未披露',evidence=[{'document_id':'fixture','pdf_page':1,'quote':'完整发行条款'}])
        self.assertTrue(self.check(b)['pass'])
        fact['status']='unresolved'
        self.assertFalse(self.check(b)['pass'])

    def test_cornerstones_with_names_require_combined_percentage(self):
        b=self.bundle()
        cornerstone=next(p for p in b['article']['blocks'] if p['text'].startswith('基石：'))
        cornerstone['text']='基石：有，示例资本及甲基金，合计认购约16.1%（中位价）'
        self.assertTrue(self.check(b)['pass'])
        cornerstone['text']='基石：有，示例资本及甲基金'
        self.assertFalse(self.check(b)['pass'])

    def test_issuance_notes_belong_in_relevant_analysis_without_losing_fact_checks(self):
        b=self.bundle()
        index=next(i for i,p in enumerate(b['article']['blocks']) if p['text']==SECTIONS[3])
        note={'role':'paragraph','text':'特殊价格安排影响本次估值，须按实际定价另核。'}
        b['article']['blocks'].insert(index,note)
        self.assertTrue(any('only its ten short fields' in issue for issue in self.check(b)['blocking']))
        b['article']['blocks'].remove(note)
        b['article']['blocks'].insert(index+1,note)
        self.assertTrue(self.check(b)['pass'])
        result=apply_offer_editorial({'pass':False,'blocking':['missing special price evidence']},b)
        self.assertIn('missing special price evidence',result['blocking'])

    def test_unknown_eleventh_issuance_field_cannot_bypass_ten_field_limit(self):
        b=self.bundle()
        index=next(i for i,p in enumerate(b['article']['blocks']) if p['text']==SECTIONS[3])
        b['article']['blocks'].insert(index,{'role':'field','text':'预计上市：测试'})
        self.assertTrue(any('exactly ten fields' in issue for issue in self.check(b)['blocking']))
