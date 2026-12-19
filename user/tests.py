from datetime import timedelta

from rest_framework_simplejwt.tokens import RefreshToken
from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase


class AuthenticationTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.credentials = {"email": "tester@example.com", "password": "test-password"}
        cls.user = get_user_model().objects.create_user(username="tester", **cls.credentials)

    def test_token_lifecycle(self):
        login = self.client.post("/user/login/", self.credentials, format="json")
        self.assertEqual(login.status_code, 200)
        self.assertEqual(login.data["user"], {"id": self.user.pk, "username": "tester"})
        refresh = {"refresh": login.data["refresh"]}
        renewed = self.client.post("/user/refresh/", refresh)
        self.assertEqual(renewed.status_code, 200)
        for token in (login.data["access"], renewed.data["access"]):
            me = self.client.get("/treatment/status/", HTTP_AUTHORIZATION=f"Bearer {token}")
            self.assertEqual(me.status_code, 200)
        self.assertEqual(self.client.post("/user/logout/", refresh).status_code, 200)
        self.assertEqual(self.client.post("/user/refresh/", refresh).status_code, 401)

    def test_email_login(self):
        data = dict(self.credentials, email="TESTER@example.com")
        self.assertEqual(self.client.post("/user/login/", data).status_code, 200)
        get_user_model().objects.create_user(username="other", email=data["email"])
        self.assertEqual(self.client.post("/user/login/", data).status_code, 401)

    def test_username_alone_is_rejected(self):
        data = {"username": "tester", "password": self.credentials["password"]}
        self.assertEqual(self.client.post("/user/login/", data).status_code, 400)

    def test_invalid_credentials(self):
        data = dict(self.credentials, password="wrong")
        self.assertEqual(self.client.post("/user/login/", data).status_code, 401)

    def test_missing_or_invalid_tokens(self):
        self.assertEqual(self.client.get("/treatment/status/").status_code, 401)
        for url in ("/user/logout/", "/user/refresh/"):
            self.assertEqual(self.client.post(url, {}).status_code, 400)
            self.assertEqual(self.client.post(url, {"refresh": "invalid"}).status_code, 401)

    def test_superuser_admin_access(self):
        admin = get_user_model().objects.create_superuser(
            username="admin", password="admin-test-password"
        )
        self.assertTrue(admin.is_staff)
        self.assertTrue(admin.is_superuser)
        self.assertTrue(self.client.login(username="admin", password="admin-test-password"))
        for path in ("/admin/user/user/add/", f"/admin/user/user/{self.user.pk}/change/"):
            self.assertEqual(self.client.get(path).status_code, 200)

    def test_expired_access_can_be_replaced(self):
        refresh = RefreshToken.for_user(self.user)
        access = refresh.access_token
        access.set_exp(lifetime=timedelta(seconds=-1))
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        self.assertEqual(self.client.get("/treatment/status/").status_code, 401)
        response = self.client.post("/user/refresh/", {"refresh": str(refresh)})
        self.assertEqual(response.status_code, 200)
        self.assertIn("access", response.data)

    def test_wrong_token_type_and_expired_refresh(self):
        refresh = RefreshToken.for_user(self.user)
        access = refresh.access_token
        headers = {"HTTP_AUTHORIZATION": f"Bearer {refresh}"}
        self.assertEqual(self.client.get("/treatment/status/", **headers).status_code, 401)
        refresh.set_exp(lifetime=timedelta(seconds=-1))
        for token in (access, refresh):
            for path in ("/user/refresh/", "/user/logout/"):
                response = self.client.post(path, {"refresh": str(token)})
                self.assertEqual(response.status_code, 401)

    def test_inactive_user_cannot_login_or_refresh(self):
        refresh = RefreshToken.for_user(self.user)
        self.user.is_active = False
        self.user.save()
        self.assertEqual(self.client.post("/user/login/", self.credentials).status_code, 401)
        response = self.client.post("/user/refresh/", {"refresh": str(refresh)})
        self.assertEqual(response.status_code, 401)

    def test_admin_password_controls(self):
        admin = get_user_model().objects.create_superuser(username="manager", password="test-pass")
        self.client.force_login(admin)
        for path in ("add/", f"{self.user.pk}/password/"):
            response = self.client.get("/admin/user/user/" + path)
            self.assertContains(response, "user/show_password.js", count=1)
            self.assertContains(response, 'name="password1"')
            self.assertContains(response, 'name="password2"')
