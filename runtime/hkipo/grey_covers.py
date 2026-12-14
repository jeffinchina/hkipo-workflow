"""Select only preconfigured grey-market covers, independently of the IPO pool."""
import re

from .render_profile import NEWS_CROP_RATIOS, validate_cover_info


LABELS = {'surprise': '惊讶', 'tears': '流泪'}
_TONE = re.compile(
    r'(?P<surprise>没有破发|没破发|未破发|没有亏|没亏|不亏|不负众望|虚惊一场|好事|好消息|利好|'
    r'超预期|大涨|大赚|赚了|吃肉|有肉|惊喜|翻倍|暴涨|涨疯|涨爆|开门红|开香槟|大红包|开心|回血|起飞)'
    r'|(?P<tears>没有惊喜|不及预期|低于预期|没肉|没赚|不太?开心|坏消息|心慌|不爽|失望|难受|利空|负面|'
    r'踩雷|担心成真|破发|跌破发行价|大跌|暴跌|跌惨|惨了|吃面|亏损|亏了|血亏|亏钱|割肉|亏惨|'
    r'翻车|扑街|流泪|哭了|被套|中招|白忙|凉了|凉凉|心塞|扎心|难过|悲剧|伤心|倒霉|被坑|绿了|崩了|下跌)')


def choose_tone(row):
    """An explicit header wins. Do not let unrelated stocks later in the note vote."""
    if row.get('cover_choice') is not None:
        return row['cover_choice'], 'author'
    lead = next((line for line in row['body'].splitlines() if line.strip()), '')
    for origin, text in (('title', row['title']), ('lead', lead)):
        # A turn in tone near the end of the headline takes precedence.
        matches = list(_TONE.finditer(text))
        if matches:
            return matches[-1].lastgroup, origin
    return 'surprise', 'default'


def grey_cover(row, profiles, excluded=()):
    """Never reuse an offer cover, its crop, a reply attachment or an arbitrary ID."""
    choice, origin = choose_tone(row)
    if choice not in LABELS or not isinstance(profiles, dict):
        return None
    selected = profiles.get(choice)
    if not isinstance(selected, dict):
        return None
    media = selected.get('thumb_media_id')
    if (not isinstance(media, str) or not media.strip() or media.strip() != media
            or media in excluded or any(isinstance(profiles.get(key), dict)
            and profiles[key].get('thumb_media_id') == media for key in LABELS if key != choice)):
        return None
    try:
        crop = validate_cover_info(selected.get('cover_info'))
    except ValueError:
        return None
    if not crop or len(crop['crop_percent_list']) != len(NEWS_CROP_RATIOS):
        return None
    return {'thumb_media_id': media, 'cover_info': crop, 'choice': choice, 'origin': origin}
