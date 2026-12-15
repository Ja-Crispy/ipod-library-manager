"""Recording-version guards. A metadata match never authenticates a studio master."""
import re


def version_markers(value):
    value=str(value or '')
    result=set()
    annotations=' '.join(re.findall(r'[\[(]([^\])]+)[\])]',value))
    if re.search(r'\blive\b',annotations,re.I) or re.search(r'\blive\s+(?:at|in|from|on|album|concert)\b|(?:^|[-–—])\s*live\s*$|\bin concert\b|\b(?:coachella|wacken|hellfest|glastonbury|lollapalooza|soundboard|audience recording|taper|bootleg)\b',value,re.I):
        result.add('live')
    if re.search(r'\bunplugged\b',value,re.I):result.add('live')
    if re.search(r'\blive[\s:,_-]+(?:crowd(?:[\s_-]+pov)?|pov)\b',value,re.I):result.add('live')
    for marker,pattern in {
        'performance':r'\b(?:playthrough|performance|rehearsal)\b',
        'session':r'\b(?:session|sessions)\b',
        'acoustic':r'\b(?:acoustic|unplugged)\b',
        'remix':r'\bremix\b', 'cover':r'\bcover\b', 'karaoke':r'\bkaraoke\b',
        'instrumental':r'\binstrumental\b',
        'speed_changed':r'\b(?:slowed|nightcore|sped[ -]?up)\b',
        'bass_boosted':r'\bbass[\s_-]*boost(?:ed)?\b',
        'surround':r'\b(?:surround|dolby|atmos|quadraphonic|downmix|8d)\b|\b[57][.]1\b',
        'alternate_arrangement':r'\b(?:chiptune|soundfonts?|midi|pokelyphia|pokeversion)\b|(?<!\d)8[ -]?bit\b',
    }.items():
        if re.search(pattern,value,re.I):result.add(marker)
    for annotation in re.findall(r'[\[(]([^\])]+)[\])]',value):
        if re.search(r'(?:version|arrangement)\b',annotation,re.I) and not re.fullmatch(
            r'\s*(?:(?:original|album|studio|stereo|mono|acoustic|instrumental|live)\s*version|(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?)\s*',annotation,re.I):
            result.add('alternate_arrangement')
    return result


def requested_versions(track):
    result=set()
    for value in (track.get('name',''),track.get('album','')):
        annotations=' '.join(re.findall(r'[\[(]([^\])]+)[\])]',value))
        trailing=re.search(r'\s[-–—]\s(.+)$',value)
        if trailing:annotations+=' '+trailing[1]
        result |= version_markers('('+annotations+')')
        if re.search(r'^live\s+(?:at|in|from)\b|\bunplugged\b',value,re.I) or (value==track.get('album') and value.strip().casefold()=='live'):
            result.add('live')
        if re.search(r'\bunplugged\b',value,re.I):result.add('acoustic')
    return result


def recording_rejection_reasons(track,title='',album='',description='',audio_channels=None,require_requested=True):
    wanted=requested_versions(track)
    # Natural titles such as "Live Forever" or "Cover Me" do not authorize a variant.
    base=re.split(r'\s*\(|\s*\[|\s[-–—]\s',track.get('name',''),maxsplit=1)[0]
    title=re.sub(re.escape(base),' ',str(title),count=1,flags=re.I) if base else str(title)
    found=version_markers(title+' '+str(album or ''))
    description=str(description or '')
    if re.search(r'\b(?:recorded|performed|filmed|captured)\s+live\b|\blive\s+(?:performance|recording|session)\b|\b(?:soundboard|audience recording|taper|bootleg)\b',description,re.I):found.add('live')
    if re.search(r'\b(?:guitar|drum|bass)\s+playthrough\b',description,re.I):found.add('performance')
    if re.search(r'\b(?:5[.]1|7[.]1|surround sound|dolby atmos|8d audio)\b',description,re.I):found.add('surround')
    if re.search(r'\b(?:chiptune|soundfonts?|pokelyphia|pokeversion|midi arrangement)\b|(?<!\d)8[ -]?bit\b',description,re.I):found.add('alternate_arrangement')
    reasons=['unrequested '+m+' recording or mix' for m in sorted(found-wanted)]
    for marker in (wanted if require_requested else set()) & {'live','acoustic','remix','cover','instrumental','speed_changed','bass_boosted','surround','performance','session','karaoke','alternate_arrangement'}:
        if marker not in found:reasons.append('requested '+marker+' version is not identified')
    if audio_channels is not None and int(audio_channels)>2:reasons.append('multichannel source is not the requested stereo album audio')
    return reasons


def archive_rejection_reasons(track,item,file=None):
    metadata=item.get('metadata') or {}
    def text(value):
        return '; '.join(map(str,value)) if isinstance(value,list) else str(value or '')
    title=text(metadata.get('title'));description=text(metadata.get('description'))
    provenance=' '.join(text(metadata.get(k)) for k in ('title','description','source','subject','collection'))
    reasons=[]
    physical_source=' '.join(text(metadata.get(k)) for k in ('title','source','subject'))+' '+text((file or {}).get('name'))
    if re.search(r'\bvinyl\b|\btest[ _-]*pressing\b|\bneedledrop\b|\bturntable\b',physical_source,re.I) or re.search(r'\bvinyl.{0,40}(?:rip|test pressing|transfer|recording)|(?:ripped|sourced|captured).{0,40}\bvinyl\b|\btest pressing\b|\bturntable\b',description,re.I):
        reasons.append('declared vinyl/test-pressing transfer is not the requested digital album source')
    if re.search(r'vinyl[ _-]*rip|needledrop|de[ -]?click|youtube\s+ripp|missing\s+sections|speed\s+and\s+pitch\s+(?:restor|adjust)|(?:restored|rebuilt).{0,100}(?:youtube|missing)',provenance,re.I):
        reasons.append('vinyl/restored/hybrid source is not an authenticated digital album source')
    if re.search(r'album.+\bin\s+[.]?mp3\s+format',re.sub('<[^>]+>',' ',description),re.I):
        reasons.append('uploader describes an MP3 source despite a lossless container')
    reasons += recording_rejection_reasons(track,title=title,description=description,require_requested=False)
    if file:
        reasons += recording_rejection_reasons(track,title=title+' '+text(file.get('title'))+' '+text(file.get('name')),album=text(file.get('album')))
        if str(file.get('original','')).lower().endswith(('.mp3','.aac','.opus','.ogg')):
            reasons.append('lossless file is declared a derivative of compressed audio')
    return sorted(set(reasons))
