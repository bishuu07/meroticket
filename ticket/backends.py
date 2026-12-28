from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.db.models import Q


class EmailOrUsernameBackend(ModelBackend):
    """Authenticate with either username or email (case-insensitive email)."""

    def authenticate(self, request, username=None, password=None, **kwargs):
        UserModel = get_user_model()
        if username is None:
            username = kwargs.get(UserModel.USERNAME_FIELD)
        if not username or not password:
            return None
        users = UserModel._default_manager.filter(Q(username__iexact=username) | Q(email__iexact=username))
        for user in users.order_by("id"):
            if user.check_password(password) and self.user_can_authenticate(user):
                return user
        # Run the hasher once to reduce timing differences for unknown users
        UserModel().set_password(password)
        return None
