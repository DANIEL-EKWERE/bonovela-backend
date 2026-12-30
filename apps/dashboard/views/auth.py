from django.contrib import messages
from django.contrib.auth import logout, views as auth_views
from django.shortcuts import redirect
from django.views.decorators.csrf import csrf_exempt

# Drama Studio is closed for now: drama creators can't sign in to the dashboard.
DRAMA_CLOSED = 'Drama Studio is closed for now.'


class LoginView(auth_views.LoginView):
    template_name = 'dashboard/login.html'
    redirect_authenticated_user = True

    def form_valid(self, form):
        if form.get_user().is_suspended:
            messages.error(self.request, 'This account is suspended.')
            return redirect('dashboard:login')
        if form.get_user().is_drama_creator:
            messages.error(self.request, DRAMA_CLOSED)
            return redirect('dashboard:login')
        from apps.users.emails import needs_verification, send_verification
        if needs_verification(form.get_user()):
            if send_verification(form.get_user()):
                messages.error(self.request, 'Please confirm your email first. We just sent you a new activation link.')
            else:
                messages.error(self.request, "Please confirm your email first. We couldn't send a new activation "
                                             'link just now; try again in a few minutes.')
            return redirect('dashboard:login')
        response = super().form_valid(form)
        from apps.users.ip import record
        record(form.get_user(), self.request, 'login')
        return response

    def get_success_url(self):
        """Back to the page that asked for sign-in; otherwise authors start in
        their Author dashboard and everyone else on the home page."""
        if self.get_redirect_url():
            return self.get_redirect_url()
        from django.urls import reverse
        return reverse('dashboard:author_stories') if self.request.user.is_author else super().get_success_url()


def signup(request):
    """Create a Bonovela account on the web: the same rules as the app. The
    account starts as a reader and becomes an author from the Author Center."""
    from django.shortcuts import render

    from apps.api.serializers import RegisterSerializer
    from apps.users.emails import needs_verification, send_verification
    from apps.users.ip import record
    if request.user.is_authenticated:
        return redirect('dashboard:home')
    data = {k: request.POST.get(k, '').strip() for k in ('first_name', 'last_name', 'pen_name', 'email')}
    errors = {}
    if request.method == 'POST':
        if not data['first_name'] or not data['last_name']:
            errors['name'] = 'Enter your first and last name.'
        if request.POST.get('password', '') != request.POST.get('password2', ''):
            errors['password2'] = 'The passwords do not match.'
        if not request.POST.get('agree'):
            errors['agree'] = 'Please accept the Terms of Service and Privacy Policy.'
        ser = RegisterSerializer(data={'email': data['email'], 'password': request.POST.get('password', ''),
                                       'name': data['pen_name']})
        if not ser.is_valid():
            errors.update({k: v[0] for k, v in ser.errors.items()})
        if not errors:
            user = ser.save()
            user.first_name, user.last_name = data['first_name'][:150], data['last_name'][:150]
            user.save(update_fields=['first_name', 'last_name'])
            record(user, request, 'signup')
            from apps.users import referrals
            from apps.users.ip import client_ip
            referrals.attach(user, request.POST.get('ref', ''), client_ip(request))
            if needs_verification(user):
                if not send_verification(user):
                    return render(request, 'dashboard/account_message.html', {
                        'title': 'Account created',
                        'message': f"We couldn't send the activation email to {user.email} just now. Try signing in "
                                   'in a few minutes and we will send a new link.'})
                return render(request, 'dashboard/account_message.html', {
                    'title': 'Check your email \U0001f4ec',
                    'message': f'We sent an activation link to {user.email}. Tap it to activate your account, '
                               'then sign in. Check your spam folder if it is not in your inbox.'})
            from django.contrib.auth import login
            login(request, user, backend='django.contrib.auth.backends.ModelBackend')
            return redirect('dashboard:home')
    return render(request, 'dashboard/signup.html', {
        'data': data, 'errors': errors, 'ref': (request.POST.get('ref') or request.GET.get('ref', ''))[:20]})


def home(request):
    """Visitors see the public home page; signed-in users go to their area."""
    if not request.user.is_authenticated:
        from .public import landing
        return landing(request)
    user = request.user
    if user.is_platform_admin:
        return redirect('dashboard:admin_home')
    if user.is_editor:
        return redirect('dashboard:editorial_home')
    if user.is_drama_creator:
        # Drama Studio is closed for now; was: redirect('dashboard:drama_list')
        logout(request)
        messages.error(request, DRAMA_CLOSED)
        return redirect('dashboard:login')
    if user.is_marketing:
        return redirect('dashboard:marketing_home')
    if user.is_finance:
        return redirect('dashboard:finance_home')
    # Readers and authors get the Discover home page, as when they open the
    # app; authors reach their dashboard from Author Center.
    from .public import landing
    return landing(request)


# -- Account confirmation & password reset (links from noreply@bonovela.com) --
def _user_from(uidb64):
    from django.utils.encoding import force_str
    from django.utils.http import urlsafe_base64_decode

    from apps.users.models import User
    try:
        return User.objects.get(pk=force_str(urlsafe_base64_decode(uidb64)))
    except (User.DoesNotExist, ValueError, TypeError, OverflowError):
        return None


def verify_email(request, uidb64, token):
    from django.shortcuts import render

    from apps.users.emails import verify_token
    user = _user_from(uidb64)
    ok = bool(user) and (user.email_verified or verify_token.check_token(user, token))
    if ok and not user.email_verified:
        user.email_verified = True
        user.save(update_fields=['email_verified'])
    return render(request, 'dashboard/account_message.html', {
        'title': 'Account activated \U0001f389' if ok else 'Link expired',
        'message': 'Your Bonovela account is active. Sign in on the Bonovela app or website.' if ok else
        'This activation link is no longer valid. Open the app and sign in to get a new one.',
    })


def password_reset_request(request):
    """Web: 'Forgot password?' \u2014 email a reset link."""
    from django.shortcuts import render

    from apps.users.emails import send_password_reset
    from apps.users.models import User
    sent = False
    if request.method == 'POST':
        user = User.objects.filter(email__iexact=request.POST.get('email', '').strip(), is_active=True).first()
        if user:
            send_password_reset(user)
        sent = True  # same answer either way: don't reveal who has an account
    return render(request, 'dashboard/password_reset.html', {'sent': sent})


def password_reset_confirm(request, uidb64, token):
    from django.contrib.auth.forms import SetPasswordForm
    from django.contrib.auth.tokens import default_token_generator
    from django.shortcuts import render
    user = _user_from(uidb64)
    valid = bool(user) and default_token_generator.check_token(user, token)
    form = SetPasswordForm(user, request.POST or None) if valid else None
    if valid and request.method == 'POST' and form.is_valid():
        form.save()
        if not user.email_verified:  # the link proves they own the address
            user.email_verified = True
            user.save(update_fields=['email_verified'])
        return render(request, 'dashboard/account_message.html', {
            'title': 'Password changed', 'message': 'You can now sign in with your new password.'})
    return render(request, 'dashboard/password_reset_confirm.html', {'form': form, 'valid': valid})


def invite(request):
    """Invite Friends & Earn, for signed-in readers (not on the public site)."""
    from django.contrib.auth.views import redirect_to_login
    from django.core.exceptions import ValidationError
    from django.shortcuts import render

    from apps.users import referrals
    if not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    if request.method == 'POST':
        try:
            bonus = referrals.claim(request.user)
            messages.success(request, f'+{bonus} bonus added to your wallet. Thank you for spreading Bonovela!')
        except ValidationError as e:
            messages.error(request, e.messages[0])
        return redirect('dashboard:invite')
    info = referrals.status(request.user)
    return render(request, 'dashboard/invite.html', {
        'r': info, 'pct': round(info['qualified'] * 100 / info['required'])})


# Signing out needs no form token: the worst a forged sign-out can do is sign
# someone out, and a stale page (Back button, another tab) must never block it.
@csrf_exempt
def sign_out(request):
    logout(request)
    return redirect('dashboard:home')


def csrf_failure(request, reason=''):
    """Settings.CSRF_FAILURE_VIEW: a page left open too long (or reopened with
    Back after signing in or out elsewhere) can't be sent; say so plainly."""
    from django.shortcuts import render
    return render(request, 'dashboard/account_message.html', {
        'title': 'This page has expired',
        'message': 'Please go back, refresh the page and try again. This happens when a page was left open for a '
                   'while, or after you signed in or out in another tab.'}, status=403)
