"""Offer-only editorial checks; never substitutes for source/fact review."""
import re
from calendar import monthrange
from datetime import date, timedelta
from .contracts import CORE_FIELDS

SECTIONS=['一、基本情况','二、财务情况','三、发行情况','四、估值分析','五、最后总结']
FIELDS=['申购时间','发行价格','每手股数','入场费','发行数量','市值','绿鞋','发行方案','保荐人','基石']
HOOK_MAX_CHARACTERS = 45
RATING = re.compile(r'(?<![\d.])(?P<score>10(?:\.0)?|[0-9](?:\.[0-9])?)\s*(?:分|[/／]\s*10(?:\s*分)?)(?![\d.])')


def rating_issues(text):
    """Only the editorial score is exempt from numeric fact attribution."""
    scores = list(RATING.finditer(text))
    if len(scores) != 1:
        return ['editorial: final rating must contain exactly one score from 0 to 10']
    without_score = text[:scores[0].start()] + text[scores[0].end():]
    if re.search(r'\d', without_score):
        return ['editorial: rating contains another numeric claim; move factual numbers to a referenced block']
    return []

READER_POLICY = '''
成稿显示与内部事实账本分开验收：原文精确值、引文、单位/期间/币种、完整名单与条件必须完整核实；
正文金额、百分比和倍数最多两位小数，通常一位或两位，按显示单位正确四舍五入即可。
不要把正确舍入判成数据错误，不要求正文展现所有精确值、计算参数、查证过程、借股/终止/稳价等一般条件。
底稿遗漏仍须修复；正文未复述无实质影响的标准条件不是遗漏，不得据此blocking或强行加长正文。
只有真正影响读者理解业务、利润质量、价格成本、货量、参与条件或核心结论的遗漏才阻断；每项指出具体误导后果。
基本情况的开头按「公司全称、成立年份、总部所在地、主要业务或产品」排列。首句写出公司全称、成立年份和总部，再介绍业务。
成立年份与总部所在地分别留有正式原文事实及引文；经营创立年份、法律注册年份和改制年份须区分，总部不可拿注册地址代替。资料尚未确认时继续补源，不能为凑句式猜测。
五个章节标题逐字使用「一、基本情况」「二、财务情况」「三、发行情况」「四、估值分析」「五、最后总结」，不要省略编号。
五节之前只放一个hook：一句短引言，目标15—30字，去空白后最多45字，只点一个最值得关注、有话题或争议的点，可轻微调侃；不堆逗号硬塞多点，不复述基本情况。
基本情况默认一个自然段，身份之后直接用普通话解释业务和用途，不先堆术语再另起一段重复解释。
财务按营收/未调整利润列年度短行，再接一个最新一期和全年盈亏预期的短段；其他指标只选最影响判断的一项，必要时再补一句。
历史年度短行只写「2023年：…」这样的年份标签，不写「财年」或跨年简称；具体年份由引用事实的真实完整期间确定，不固定某组三年。自然年直接用该年，非自然年度按实际起始年标记，并在财务开头简短说明起止月日和「年份按起始年标记」，例如「按4月1日至次年3月31日统计，年份按起始年标记」。不能把所有年份机械减一，也不能把跨年数据冒称自然年；facts.period、原始年键和数值保持真实原文口径。
当前及最新一期数据放在历史年度行后的同一个短段，写清实际起止月份；只有原文真实披露全年展望时才写，并保留其实际年度窗口，跨至次年的展望不能写成当年自然年预期。没有披露就省略，不虚构全年数值或趋势。
同币种在财务开头说明一次，年度各行不重复币种。默认不另列经调整利润，不主动加入实际与调整后指标的通用讨论；只有本篇实际使用该指标作估值或盈利质量比较时，才写必要数值和一句口径区别。
利润原因、现金流、赎回负债重分类等均完整核验，但不逐项复述；只有省略会实质误导本篇盈利判断才写一句主因。相同判断不跨财务、估值和总结重复解释。
陌生业务缩写首次用普通话说明实际产品或用途，能不用就不用。
发行情况保留十项，一项一行，各行末尾不用中文句号或英文句点。申购时间通常只写起止日期，影响读者操作的特殊时点才补。发行数量只写初始香港公开发售手数。
发行价格只列本次指示价或区间，每手股数、入场费和市值直接给数值、单位或区间，不附说明。常规时区、渠道截单、计算步骤、佣金征费组成和待定价格说明放底稿。
发行部分只有十行，不另接条件分支或上市日期段落。特殊价格下调等确实改变判断时，在估值或总结对应处用一句说明一次，保留必要条件，不在价格字段展开。
估值默认一短段，先找同行读者较熟悉的已上市龙头作参照，说清新股相对偏贵、便宜或合理。优先同报告期、同利润口径PE；亏损股可用PS，不能用新股PS直接对龙头PE，也不能因有行业名气就忽视商业模式差异。两家公司、股价/估值时点、期间、币种换算、利润归属与调整口径和计算都须有来源，并说明关键可比边界。没有足够可比证据时输出needs_source/缺口，写清拟对比龙头的名称、所缺正式报告及报告期、所缺报价或汇率日期，便于上游实际补资料；不能只写增长预期代替估值，也不能猜龙头市值或倍数。
不重复发行栏市值或财务数字。不依赖价格下调分支作判断时，不复述下调幅度、最低价格、协商程序和备选市值，完整留底稿即可；真正影响本篇成本判断的例外仍必须简短保留。
发行方案用本次条款支持的最短表述。正式文件明确机制，或适用规则和本次条款足以在底稿中证明机制时，可以只写「B 机制」等已核实的简称。其余情况用一句话写准机制。
发行方案避免重复初始手数、全球发行及国际配售，省去常规酌情分配流程。回拨倍数和数字上限只在改变判断时才写。引用条件上限时，保留最短的实质条件，使上限的适用范围清楚。
来源和事实已核实后，若发行情况仍明显重复或堆砌常规条款，独立复核应给出 needs_revision，指出具体 block_index 和最短准确改法。合理措辞和长度可以变化。
绿鞋结论核实后只写「有」或「无」；基石核实后写「无」或「有，机构名称，合计认购约X%」，必要价格口径用短括注。完整适用条件、名单、分母在底稿核验。
「无」须有正式来源支持确实不存在。未核实或未披露的事实保持相应状态，资料缺口继续后台补源。
独立核验不得读作者自评通过结论；全部事实和数字要准确，表达简洁不降低底稿核验要求。
最后总结先列3—4个编号短条，再以一个rating角色段落给出一句综合点评和十分制建议评分。评分是编辑观点，不是PDF事实或情绪评分；有作者当次明确分数时优先采用，未给时可拟建议分数，不得伪造作者已给分或仓位。author_inputs_used只记真实授权/输入。rating段除评分外不夹带其他数字事实。评分之后可接一句有当次依据的市场提示，无依据则省略。
正文bundle不手写点赞引流、标准风险提示或二维码；由统一渲染器追加一次。signature角色可保留署名，不能因此重复文末模块。
'''


def basic_information_issues(blocks, facts):
    if not blocks:
        return ['editorial: basic information must open with legal company name, founding year and headquarters']
    opening = blocks[0]['text'].strip().split('。', 1)[0]
    # Check the visible ordering. Exact company identity, script variants,
    # incorporation dates and the meaning of headquarters remain source-review
    # decisions, rather than guesses based on a name or address string.
    legal_name = facts.get('issuer_legal_name', {}).get('value', '').strip()
    named_opening = bool(legal_name and opening.startswith(legal_name)) or bool(re.match(
        r'.{2,100}?(?:股份有限公司|有限责任公司|有限責任公司|有限公司|Limited|LIMITED|Corporation|Inc\.?)(?=[（(，,于於成创創前\d\s])',
        opening,
    ))
    founding = re.search(r'(?:成立|创立|創立|创办|創辦)[于於]?(?:18|19|20)\d{2}年|(?:18|19|20)\d{2}年(?:成立|创立|創立|创办|創辦)', opening)
    headquarters = re.search(r'总部(?:位于|设于|设在|在)|總部(?:位於|設於|設在|在)', opening)
    if not named_opening or not founding or not headquarters or founding.end() > headquarters.start():
        return ['editorial: basic information must open with legal company name, founding year and headquarters']
    return []


def public_presentation_issues(blocks):
    errors=[]
    for index,block in enumerate(blocks):
        text=re.sub(r'https?://\S+','',block['text'])
        if re.search(r'(?<![A-Za-z0-9_.])\d+(?:,\d{3})*\.\d{3,}(?![A-Za-z0-9_.])',text):
            errors.append(f'editorial: body block {index} exceeds two decimal places; round display, preserve exact audit values')
        if re.search(r'PDF\s*第\s*\d+\s*页|not_disclosed|unresolved|source_refs|fact_ids?|逐页核验|核验链路|已通读.*逐页',text):
            errors.append(f'editorial: body block {index} contains internal audit wording')
    return errors


_PERIOD_DATE = r'(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?'
_ANNUAL_LINE = re.compile(r'^\s*(\d{4})(?:[/／]\d{2,4})?\s*(财年|財年|年度|年)?(?:\s*[（(][^）)]{0,60}[）)])?\s*[：:]')


def _annual_start(end):
    # Preserve a month-end boundary across leap years: a February-ending year
    # begins on March 1 even when the preceding February has an extra day.
    previous_last = monthrange(end.year - 1, end.month)[1]
    previous_day = previous_last if end.day == monthrange(end.year, end.month)[1] else min(end.day, previous_last)
    previous = date(end.year - 1, end.month, previous_day)
    return previous + timedelta(days=1)


def _complete_annual_period(period):
    """Read explicit full-year periods, never infer a year from a fact's key."""
    text = re.sub(r'\s+', '', period)
    ended = re.fullmatch(r'(?:截至|截止)' + _PERIOD_DATE + r'止(?:年度|全年)', text)
    span = re.fullmatch(_PERIOD_DATE + r'(?:至|到|—|–|-|~|～)' + _PERIOD_DATE + r'(?:止)?(?:年度|全年)?', text)
    try:
        if ended:
            end = date(*map(int, ended.groups()))
            return _annual_start(end), end
        if span:
            start = date(*map(int, span.groups()[:3]))
            end = date(*map(int, span.groups()[3:]))
            if start == _annual_start(end):
                return start, end
    except ValueError:
        pass
    return None


def financial_year_issues(blocks, bundle):
    """Check annual display rows only; recent prose and valuation stay separate.

    These date/label checks do not establish semantic source accuracy. The
    independent reviewer still verifies actual periods and every forecast.
    """
    facts = {f.get('id'): f for f in bundle['facts'] if f.get('id')}
    calculations = {c['id']: c for c in bundle.get('calculations', [])}

    def periods(ids, seen=frozenset()):
        if len(seen) >= 32:
            return set()
        found = set()
        for fid in ids:
            if fid in seen:
                continue
            if fid in facts and facts[fid].get('status') == 'supported':
                period = _complete_annual_period(facts[fid].get('period', ''))
                if period:
                    found.add(period)
            elif fid in calculations:
                found.update(periods(calculations[fid]['input_fact_ids'], seen | {fid}))
        return found

    errors = []
    noncalendar = set()
    first_row = None
    for index, block in enumerate(blocks):
        row = _ANNUAL_LINE.match(block['text'])
        if not row:
            continue
        if first_row is None:
            first_row = index
        if not re.match(r'^\s*\d{4}\s*年\s*[：:]', block['text']):
            errors.append('editorial: historical financial rows must use a single starting-year label such as YYYY年, without 财年')
        actual = periods(block.get('fact_ids', []))
        if not actual:
            errors.append('editorial: each historical financial row must reference an explicit complete annual period; recent or unresolved periods belong in the following paragraph')
            continue
        matched = [(start, end) for start, end in actual if int(row.group(1)) == start.year]
        if not matched:
            errors.append('editorial: historical financial year label must match the referenced annual period start year, not its end year or a guessed calendar year')
        # Comparative inputs may also be cited. Their meaning is checked by B;
        # do not mistake the prior-year denominator for the displayed row year.
        for start, end in matched:
            if (start.month, start.day, end.month, end.day) != (1, 1, 12, 31):
                noncalendar.add((start.month, start.day, end.month, end.day,
                                 end.day == monthrange(end.year, end.month)[1]))
    prefix = re.sub(r'\s+', '', '\n'.join(b['text'] for b in blocks[:first_row])) if first_row is not None else ''
    for start_month, start_day, end_month, end_day, month_end in noncalendar:
        start_text = rf'0?{start_month}月0?{start_day}日'
        end_text = rf'0?{end_month}月(?:0?{end_day}日|末|底)' if month_end else rf'0?{end_month}月0?{end_day}日'
        if '起始年' not in prefix or not re.search(start_text + r'.{0,60}' + end_text, prefix):
            errors.append('editorial: noncalendar annual rows need an opening explanation of the actual month/day window and starting-year labels')
    return errors

def apply_offer_editorial(report,bundle):
    if bundle.get('kind')!='offer':return report
    blocks=bundle['article']['blocks'];errors=public_presentation_issues(blocks)
    facts={f['key']:f for f in bundle['facts']}
    indices=[]
    for title in SECTIONS:
        found=[i for i,b in enumerate(blocks) if b['role']=='heading' and b['text'].strip()==title]
        if len(found)!=1:errors.append('editorial: missing/duplicate section '+title)
        else:indices.append(found[0])
    if len(indices)==5 and indices!=sorted(indices):errors.append('editorial: section order')
    if len(indices)==5 and indices==sorted(indices):
        intro=[b for b in blocks[:indices[0]] if b['text'].strip()]
        if len(intro)!=1 or intro[0]['role']!='hook':errors.append('editorial: exactly one short hook before first section')
        elif len(re.sub(r'\s+', '', intro[0]['text'])) > HOOK_MAX_CHARACTERS or len(re.findall(r'[^。！？!?]+(?:[。！？!?]+|$)', intro[0]['text'].strip())) != 1:
            errors.append('editorial: hook must be one sentence and at most 45 non-whitespace characters')
        basic=[b for b in blocks[indices[0]+1:indices[1]] if b['text'].strip()]
        errors.extend(basic_information_issues(basic, facts))
        financial=blocks[indices[1]+1:indices[2]]
        errors.extend(financial_year_issues(financial, bundle))
        if not any(b['role']=='heading' and re.fullmatch(r'营收(?:[（(][^（）()]+[）)])?',b['text'].strip()) for b in financial):errors.append('editorial: separate revenue subheading required')
        # Profit yearly groups are a default, not a compulsory shape for every issuer.
        # The independent reviewer must still verify material profit/loss disclosure.
        if not any(re.search(r'利润|亏损|盈利',b['text']) for b in blocks[indices[1]+1:indices[4]]):errors.append('editorial: profit/loss disclosure missing')
        offering=blocks[indices[2]+1:indices[3]]
        if any(b['role']!='field' for b in offering):
            errors.append('editorial: issuance section contains only its ten short fields; move material analysis to valuation or conclusion')
        fields=[b for b in offering if b['role']=='field']
        if len(fields)!=len(FIELDS):
            errors.append('editorial: issuance section must contain exactly ten fields')
        for field in fields:
            if field['text'].rstrip().endswith(('。','.')):
                errors.append('editorial: issuance fields must not end with a sentence period')
            if len(field['text'].splitlines()) != 1:
                errors.append('editorial: each issuance field must occupy one logical line')
        labels=[b['text'].split('：',1)[0].strip() for b in offering if b['role']=='field']
        actual=[s for s in labels if s in FIELDS]
        if actual!=FIELDS:errors.append('editorial: ten issuance labels required once in canonical order')
        if any(s in labels for s in ('独家保荐人','联席保荐人','联合保荐人')):errors.append('editorial: label must be 保荐人')
        quantity=[b['text'] for b in offering if b['role']=='field' and b['text'].startswith('发行数量：')]
        if quantity and not re.search(r'\d[^：]*手',quantity[0]):errors.append('editorial: public offer quantity must include lots')
        values={field['text'].split('：',1)[0]:field['text'].split('：',1)[1].strip() for field in fields if '：' in field['text']}
        if facts.get('over_allotment',{}).get('status')=='supported' and values.get('绿鞋') not in {'有','无'}:
            errors.append('editorial: verified greenshoe field must be 有 or 无')
        cornerstone=values.get('基石','')
        if (facts.get('cornerstones',{}).get('status')=='supported' and cornerstone!='无'
                and not (cornerstone.startswith('有') and re.search(r'\d(?:[\d.,]*\d)?\s*%',cornerstone))):
            errors.append('editorial: verified cornerstone field needs 无 or 有 with names and combined subscription percentage')
        valuation='\n'.join(b['text'] for b in blocks[indices[3]+1:indices[4]])
        # These checks establish a minimum comparison shape only. The genuinely
        # independent source review verifies the named listed leader, comparable
        # metric/period/profit basis, valuation date and the conclusion itself.
        if not (re.search(r'对比|相比|参照|相较|高于|低于|比较|相对', valuation)
                and re.search(r'市盈率|市销率|市净率|(?<![A-Za-z])P[ESB](?![A-Za-z])|P/E|P/S|P/B|EV/EBITDA', valuation, re.I)
                and re.search(r'贵|便宜|合理|折让|溢价|低估|高估|不宜.*判断|难以.*判断|无法.*判断', valuation)):
            errors.append('editorial: valuation needs listed-leader comparison, a comparable metric and a price judgment; reviewer must verify evidence and comparability')
        summary=blocks[indices[4]+1:]
        numbered=[i for i,b in enumerate(summary) if re.match(r'^\s*[1-4][.．、]\s*', b['text'])]
        labels=[int(re.match(r'^\s*([1-4])', summary[i]['text']).group(1)) for i in numbered]
        if labels not in ([1,2,3], [1,2,3,4]):
            errors.append('editorial: summary must contain three or four short numbered points in order')
        ratings=[i for i,b in enumerate(summary) if b['role']=='rating']
        if len(ratings)!=1 or (numbered and ratings[0] <= numbered[-1]):
            errors.append('editorial: final composite comment and rating must follow the numbered summary')
        elif ratings:
            errors.extend(rating_issues(summary[ratings[0]]['text']))
            if len(re.findall(r'[^。！？!?]+(?:[。！？!?]+|$)', summary[ratings[0]]['text'].strip())) != 1:
                errors.append('editorial: final composite comment and rating must be one sentence')
        if any(b['role']=='rating' for b in blocks[:indices[4]+1]):
            errors.append('editorial: rating belongs after the numbered summary')
    for key in CORE_FIELDS['offer']:
        if key not in facts or facts[key]['status']=='unresolved':errors.append('editorial: unresolved publication-critical field '+key)
        elif facts[key]['status'] in {'not_disclosed','not_applicable'} and (not facts[key].get('basis','').strip() or not facts[key].get('evidence')):
            errors.append('editorial: absence/non-applicability needs source scope evidence '+key)
    # Preserve every existing fact, source, arithmetic and independent-review error.
    report['blocking'].extend(errors)
    report['pass']=not report['blocking']
    report['editorial_policy']='offer-v3.3'
    return report
