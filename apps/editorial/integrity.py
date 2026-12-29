"""Bonovela Content Integrity System, as the author sees it.

* Duplicate Content Detector: before a chapter is published it is compared
  with the author's own published chapters (every book). A chapter that
  repeats an earlier one stays unpublished.
* Originality Scanner: before a contract application the whole book is
  compared with other authors' books on Bonovela. Copied chapters block the
  application until they are corrected.

Both report the exact chapter, the matched passage and the original source,
so the author knows what to fix. Built on the shingle matching in
similarity.py; only books on Bonovela are checked, not the open web.
"""

import re
import zlib

from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.catalog.models import Chapter

from . import similarity

DUPLICATE_PCT = 30  # share of a new chapter found in one earlier chapter
ORIGINALITY_PCT = 15  # share of a chapter found in another author's chapter
MIN_SHINGLES = 20  # shorter chapters can't be judged reliably
PASSAGE_WORDS = 80

_token = re.compile(r"[A-Za-z0-9']+")


class DuplicateContent(ValidationError):
    """Publishing stopped: the chapter repeats one the author published."""

    def __init__(self, report):
        self.report = report
        super().__init__(report['message'])


def _passage(text, source_shingles):
    """The longest run of [text] that also appears in the source."""
    words = _token.findall(text or '')
    lower = [w.lower() for w in words]
    k = similarity.K
    hits = [zlib.crc32(' '.join(lower[i:i + k]).encode()) in source_shingles
            for i in range(max(0, len(lower) - k + 1))]
    best, i = None, 0
    while i < len(hits):
        if not hits[i]:
            i += 1
            continue
        j = i
        while j + 1 < len(hits) and hits[j + 1]:
            j += 1
        if not best or j - i > best[1] - best[0]:
            best = (i, j)
        i = j + 1
    if not best:
        return ''
    out = words[best[0]:best[1] + k]
    return ' '.join(out[:PASSAGE_WORDS]) + ('\u2026' if len(out) > PASSAGE_WORDS else '')


def _source(ch):
    return {'story_id': ch.story_id, 'book': ch.story.display_title, 'chapter_id': ch.pk,
            'chapter_number': ch.number, 'chapter_title': ch.display_title,
            'published_at': ch.published_at.isoformat() if ch.published_at else None}


# -- Duplicate Content Detector -----------------------------------------------
def duplicate_check(chapter):
    """The author's earlier chapter this one repeats, or None."""
    own = similarity.shingles(chapter.content)
    if len(own) < MIN_SHINGLES:
        return None
    others = (Chapter.objects.filter(story__author_id=chapter.story.author_id, status=Chapter.STATUS_PUBLISHED)
              .exclude(pk=chapter.pk).select_related('story').only('id', 'number', 'title', 'content', 'story_id',
                                                                   'published_at', 'story__title'))
    best = None
    for other in others.iterator():
        sh = similarity.shingles(other.content)
        shared = len(own & sh)
        if not shared:
            continue
        pct = round(shared * 100 / len(own))
        if pct >= DUPLICATE_PCT and (not best or pct > best[0]):
            best = (pct, other, sh)
    if not best:
        return None
    pct, other, sh = best
    where = (f'Chapter {other.number}' if other.story_id == chapter.story_id
             else f'Chapter {other.number} of "{other.story.display_title}"')
    return {
        'kind': 'duplicate', 'pct': pct, 'checked_at': timezone.now().isoformat(),
        'chapter_number': chapter.number, 'source': _source(other), 'passage': _passage(chapter.content, sh),
        'message': f'Chapter {chapter.number} repeats {pct}% of {where}, which you already published. '
                   'It was not published.',
        'correction': f'Remove or rewrite the repeated passage so this chapter is new writing, then publish again. '
                      f'If you meant to update {where}, edit that chapter instead.',
    }


def guard_publish(chapter):
    """Called by Chapter.publish(): raise DuplicateContent (and keep the
    report on the chapter) when the chapter repeats an earlier one."""
    report = duplicate_check(chapter)
    if report:
        Chapter.objects.filter(pk=chapter.pk).update(integrity=report)
        chapter.integrity = report
        raise DuplicateContent(report)
    if chapter.integrity:
        chapter.integrity = {}


# -- Originality Scanner ------------------------------------------------------
def originality_scan(story, save=True):
    """Compare every published chapter of [story] with other authors' books.
    Returns {'passed', 'checked_at', 'checked', 'rows': [...]}; each row has
    the chapter, matched passage, original source and correction."""
    idx = similarity._index()
    own_books = set(story.author.stories.values_list('id', flat=True))
    chapters = list(story.chapters.filter(status=Chapter.STATUS_PUBLISHED).order_by('number'))
    found = []
    for ch in chapters:
        sh = similarity._distinctive(similarity.shingles(ch.content), idx)
        if len(sh) < MIN_SHINGLES:
            continue
        hits = {}
        for h in sh:
            for story_id, chapter_ids in idx.get(h, {}).items():
                if story_id in own_books:
                    continue
                for cid in set(chapter_ids):
                    hits[cid] = hits.get(cid, 0) + 1
        if not hits:
            continue
        cid, shared = max(hits.items(), key=lambda kv: kv[1])
        pct = round(shared * 100 / len(sh))
        if pct >= ORIGINALITY_PCT:
            found.append((ch, cid, pct))
    sources = Chapter.objects.select_related('story').in_bulk([cid for _, cid, _ in found])
    rows = []
    for ch, cid, pct in found:
        src = sources.get(cid)
        if not src:
            continue
        # The earlier chapter is the original: an author whose work was
        # copied by someone else isn't blocked.
        if ch.published_at and src.published_at and ch.published_at < src.published_at:
            continue
        rows.append({
            'chapter_id': ch.pk, 'chapter_number': ch.number, 'chapter_title': ch.display_title, 'pct': pct,
            'source': _source(src), 'passage': _passage(ch.content, similarity.shingles(src.content)),
            'correction': f'Rewrite Chapter {ch.number} in your own words, removing the passage that matches '
                          f'"{src.story.display_title}" (Chapter {src.number}). Then scan again.',
        })
    result = {'passed': not rows, 'checked_at': timezone.now().isoformat(), 'checked': len(chapters),
              'rows': sorted(rows, key=lambda r: -r['pct'])}
    if save:
        type(story).objects.filter(pk=story.pk).update(originality=result)
        story.originality = result
    return result
