"""Editorial quality tools: AI Completion Review, Plagiarism Checker and
Duplicate Chapter Detector."""

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render

from apps.editorial import completion, similarity, team
from apps.editorial.models import CompletionApplication as Completion

from .editorial import editor_area


@editor_area
def completion_list(request):
    tab = request.GET.get('tab', 'open')
    qs = Completion.objects.filter(story__in=team.scope_books(request.user)).select_related(
        'story__author', 'story__editor', 'reviewer')
    if tab == 'open':
        qs = qs.filter(status__in=Completion.OPEN).order_by('created_at')
    else:
        qs = qs.exclude(status__in=Completion.OPEN)
    return render(request, 'dashboard/editorial/completion_list.html', {
        'apps': qs, 'tab': tab, 'ai_enabled': completion.ai_enabled(), 'lv': request.level,
    })


@editor_area
def completion_detail(request, pk):
    app = get_object_or_404(Completion.objects.select_related('story__author', 'story__genre'), pk=pk,
                            story__in=team.scope_books(request.user))
    lv = request.level
    if request.method == 'POST':
        action = request.POST.get('action')
        note = request.POST.get('note', '').strip()
        story = app.story
        if action == 'analyse':
            completion.run(app)
            messages.success(request, 'Manuscript analysed.' + (' AI review added.' if app.ai_review else ''))
        elif action in ('approve', 'changes'):
            from django.core.exceptions import PermissionDenied, ValidationError
            try:
                completion.decide(request.user, app, action == 'approve', note)
                messages.success(request, 'Completion approved \u2014 the book is now Completed and the author was notified.'
                                 if action == 'approve' else 'Returned to the author with your feedback.')
            except (ValidationError, PermissionDenied) as e:
                messages.error(request, e.messages[0] if hasattr(e, 'messages') else str(e))
            if request.POST.get('next'):
                return redirect(request.POST['next'])
        return redirect('dashboard:editorial_completion_detail', app.pk)
    if not app.analysed_at:
        app.analysis = completion.analyse(app.story)  # quick checks; AI runs on demand
    return render(request, 'dashboard/editorial/completion_detail.html', {
        'app': app, 'a': app.analysis, 'lv': lv, 'ai_enabled': completion.ai_enabled(),
    })


@editor_area
def plagiarism(request):
    books = team.scope_books(request.user).order_by('title')
    story = books.filter(pk=request.GET.get('book') or 0).first()
    report = similarity.plagiarism_report(story) if story else None
    text_result = None
    if request.method == 'POST':
        text_result = similarity.check_text(request.POST.get('text', ''))
    return render(request, 'dashboard/editorial/plagiarism.html', {
        'books': books, 'story': story, 'report': report, 'text_result': text_result,
        'text': request.POST.get('text', ''),
    })


@editor_area
def duplicates(request):
    books = team.scope_books(request.user).order_by('title')
    story = books.filter(pk=request.GET.get('book') or 0).first()
    report = similarity.duplicate_report(story) if story else None
    scan = None
    if request.GET.get('scan'):
        scan = []
        for b in books.filter(is_removed=False)[:200]:
            r = similarity.duplicate_report(b)
            if r['pairs']:
                scan.append({'story': b, 'pairs': len(r['pairs']), 'top': r['pairs'][0]['pct']})
    return render(request, 'dashboard/editorial/duplicates.html', {
        'books': books, 'story': story, 'report': report, 'scan': scan,
    })


