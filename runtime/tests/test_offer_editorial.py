import copy,unittest
from hkipo.contracts import CORE_FIELDS
from hkipo.offer_editorial import apply_offer_editorial,SECTIONS,FIELDS

class OfferEditorialTests(unittest.TestCase):
    def bundle(self):
        blocks=[{'role':'hook','text':'一句行业看点。'}]
        for title in SECTIONS:
            blocks.append({'role':'heading','text':title})
            if title==SECTIONS[0]:blocks.append({'role':'paragraph','text':'示例科技股份有限公司成立于2011年，总部位于安徽合肥，主要提供芯片产品。'})
            if title==SECTIONS[1]:blocks.extend([{'role':'heading','text':'营收'},{'role':'paragraph','text':'2025年：1亿人民币','fact_ids':['revenue']},{'role':'heading','text':'净亏损'},{'role':'paragraph','text':'2025年：亏损0.1亿','fact_ids':['profit']}])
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
        facts.extend({'id':fid,'key':'financial.'+fid,'status':'supported','period':'截至2025-12-31止年度'} for fid in ('revenue','profit'))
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

    def financial_fixture(self, period, display_year):
        b=self.bundle()
        for f in b['facts']:
            if f.get('id') in {'revenue','profit'}:
                f['period']=period
        for p in b['article']['blocks']:
            if p['text'].startswith('2025年：'):
                p['text']=p['text'].replace('2025年：',f'{display_year}年：')
        return b

    def test_noncalendar_rows_use_actual_start_year_with_one_opening_explanation(self):
        b=self.financial_fixture('截至2024-03-31止年度',2023)
        i=next(i for i,p in enumerate(b['article']['blocks']) if p['text']==SECTIONS[1])+1
        note={'role':'paragraph','text':'金额均为港元，按4月1日至次年3月31日统计，年份按起始年标记。'}
        b['article']['blocks'].insert(i,note)
        result=self.check(b)
        self.assertTrue(result['pass'],result['blocking'])
        self.assertEqual(next(f['period'] for f in b['facts'] if f.get('id')=='revenue'),'截至2024-03-31止年度')
        note['text']='金额均为港元，以下年度数据按起始年标记。'
        self.assertTrue(any('noncalendar annual rows need' in issue for issue in self.check(b)['blocking']))
        note['text']='金额均为港元，按1月1日至12月31日统计，年份按起始年标记。'
        self.assertTrue(any('noncalendar annual rows need' in issue for issue in self.check(b)['blocking']))

    def test_year_labels_follow_periods_not_fact_keys_or_wall_clock_year(self):
        for period,year in (('截至2031-12-31止年度',2031),('截至2031年12月31日止年度',2031),('2031-01-01至2031-12-31',2031)):
            with self.subTest(period=period):
                b=self.financial_fixture(period,year)
                # Fact keys deliberately retain a different source naming convention.
                next(f for f in b['facts'] if f.get('id')=='revenue')['key']='financial.revenue.2032'
                self.assertTrue(self.check(b)['pass'],self.check(b)['blocking'])
                next(p for p in b['article']['blocks'] if p['text'].startswith('2031年：'))['text']='2030年：1亿元'
                self.assertTrue(any('year label must match' in issue for issue in self.check(b)['blocking']))
        b=self.financial_fixture('截至2026-03-31止年度',2026)
        self.assertTrue(any('year label must match' in issue for issue in self.check(b)['blocking']))

    def test_historical_rows_reject_fiscal_labels_and_partial_year_rows(self):
        for label in ('2025财年','2025財年','2025年度','2025/26财年','2025财年（截至12月31日）','2025'):
            with self.subTest(label=label):
                b=self.bundle()
                next(p for p in b['article']['blocks'] if p['text'].startswith('2025年：'))['text']=label+'：1亿元'
                self.assertTrue(any('single starting-year label' in issue for issue in self.check(b)['blocking']))
        for period in ('2026-04-01至2026-07-31','截至2026-07-31止四个月','2026'):
            with self.subTest(period=period):
                b=self.financial_fixture(period,2026)
                self.assertTrue(any('explicit complete annual period' in issue for issue in self.check(b)['blocking']))

    def test_recent_financial_paragraph_and_valuation_dates_are_not_historical_rows(self):
        b=self.bundle()
        i=next(i for i,p in enumerate(b['article']['blocks']) if p['text']==SECTIONS[2])
        b['article']['blocks'].insert(i,{'role':'paragraph','text':'2026年4—7月营收增长，4—9月数据另有披露；公司预计2026年4月至2027年3月期间利润下降。','fact_ids':['recent']})
        b['facts'].append({'id':'recent','key':'financial.revenue.recent','status':'supported','period':'2026-04-01至2026-07-31'})
        next(p for p in b['article']['blocks'] if '已上市同行龙头' in p['text'])['text']='参照已上市同行龙头2025年利润计算的PE，估值有折让，两个期间的差异另须核实。'
        self.assertTrue(self.check(b)['pass'],self.check(b)['blocking'])

    def test_explicit_cross_year_span_and_calculation_inputs_keep_actual_period(self):
        b=self.financial_fixture('2028-07-01至2029-06-30',2028)
        i=next(i for i,p in enumerate(b['article']['blocks']) if p['text']==SECTIONS[1])+1
        b['article']['blocks'].insert(i,{'role':'paragraph','text':'按7月1日至次年6月30日统计，年份按起始年标记。'})
        row=next(p for p in b['article']['blocks'] if p['text'].startswith('2028年：'))
        row['fact_ids']=['converted_revenue','previous_revenue']
        b['calculations']=[{'id':'converted_revenue','input_fact_ids':['revenue']}]
        b['facts'].append({'id':'previous_revenue','key':'financial.revenue.prior','status':'supported','period':'截至2028-06-30止年度'})
        self.assertTrue(self.check(b)['pass'],self.check(b)['blocking'])

    def test_historical_label_change_cannot_clear_existing_fact_review_errors(self):
        b=self.bundle()
        report=apply_offer_editorial({'pass':False,'blocking':['independent semantic review missing']},b)
        self.assertFalse(report['pass'])
        self.assertIn('independent semantic review missing',report['blocking'])

    def test_february_year_end_keeps_march_start_across_leap_years(self):
        for period,year in (('2023-03-01至2024-02-29',2023),
                            ('2024-03-01至2025-02-28',2024),
                            ('截至2024-02-29止年度',2023),
                            ('截至2025-02-28止年度',2024)):
            with self.subTest(period=period):
                b=self.financial_fixture(period,year)
                i=next(i for i,p in enumerate(b['article']['blocks']) if p['text']==SECTIONS[1])+1
                b['article']['blocks'].insert(i,{'role':'paragraph','text':'按3月1日至次年2月末统计，年份按起始年标记。'})
                # Exact end dates remain in the facts; the shared note can name
                # February's end without inventing a leap day in other years.
                result=self.check(b)
                self.assertTrue(result['pass'],result['blocking'])
