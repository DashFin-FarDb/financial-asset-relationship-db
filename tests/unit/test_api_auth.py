"""
Comprehensive unit tests for api/auth.py module.

Tests cover:
- Secret hashing and verification
- User authentication
- JWT token creation and validation
- User repository operations
- OAuth2 integration
- Error handling and edge cases
"""

from datetime import timedelta
from unittest.mock import patch

import jwt
import pytest
from fastapi import HTTPException
from jwt import InvalidTokenError
from passlib.exc import PasswordSizeError
from starlette.requests import Request

from api.auth import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    ALGORITHM,
    SECRET_KEY,
    UserRepository,
    authenticate_user,
    create_access_token,
    get_current_active_user,
    get_current_user,
    get_password_hash,
    verify_password,
)
from api.models import User, UserInDB, UserPublic


class TestSecretHandling:
    """Test secret hashing and verification functions."""

    def test_hash_generates_hash(self):
        """Test that hashing generates a non-empty hash."""
        secret_value = "test_secret_value_123"
        hashed = get_password_hash(secret_value)

        assert hashed is not None
        assert isinstance(hashed, str)
        assert len(hashed) > 0
        assert hashed != secret_value  # Hash should not equal plaintext

    def test_hash_is_deterministic_per_run(self):
        """Test that hashing same secret twice produces different hashes (salt)."""
        secret_value = "test_secret_value_123"
        hash1 = get_password_hash(secret_value)
        hash2 = get_password_hash(secret_value)

        # With salt, hashes should be different
        assert hash1 != hash2

    def test_verify_correct_secret(self):
        """Test that correct secret verification returns True."""
        secret_value = "correct_secret_value"
        hashed = get_password_hash(secret_value)

        assert verify_password(secret_value, hashed) is True

    def test_verify_incorrect_secret(self):
        """Test that incorrect secret verification returns False."""
        secret_value = "correct_secret_value"
        wrong_secret_value = "wrong_secret_value_at_least_32_bytes_long"
        hashed = get_password_hash(secret_value)

        assert verify_password(wrong_secret_value, hashed) is False

    def test_verify_empty_secret(self):
        """Test verification with empty secret."""
        secret_value = "test_secret_value"
        hashed = get_password_hash(secret_value)

        assert verify_password("", hashed) is False

    def test_verify_secret_case_sensitive(self):
        """Test that secret verification is case-sensitive."""
        secret_value = "TestSecretValue"
        hashed = get_password_hash(secret_value)

        assert verify_password("testsecretvalue", hashed) is False
        assert verify_password("TESTSECRETVALUE", hashed) is False
        assert verify_password("TestSecretValue", hashed) is True


class TestUserRepository:
    """Test UserRepository database operations."""

    @patch("api.auth.fetch_one")
    def test_get_user_existing_user(self, mock_fetch_one):
        """Test retrieving an existing user."""
        mock_fetch_one.return_value = {
            "username": "testuser",
            "email": "test@example.com",
            "full_name": "Test User",
            "hashed_password": "stored_hash_value",
            "disabled": 0,
        }

        repo = UserRepository()
        user = repo.get_user("testuser")

        assert user is not None
        assert isinstance(user, UserInDB)
        assert user.username == "testuser"
        assert user.email == "test@example.com"
        assert user.disabled is False

    @patch("api.auth.fetch_one")
    def test_get_user_nonexistent_user(self, mock_fetch_one):
        """Test retrieving a non-existent user returns None."""
        mock_fetch_one.return_value = None

        repo = UserRepository()
        user = repo.get_user("nonexistent")

        assert user is None

    @patch("api.auth.fetch_one")
    def test_get_user_disabled_user(self, mock_fetch_one):
        """Test retrieving a disabled user."""
        mock_fetch_one.return_value = {
            "username": "disabled_user",
            "email": "disabled@example.com",
            "full_name": "Disabled User",
            "hashed_password": "stored_hash_value",
            "disabled": 1,
        }

        repo = UserRepository()
        user = repo.get_user("disabled_user")

        assert user is not None
        assert user.disabled is True

    @patch("api.auth.fetch_value")
    def test_has_users_with_users(self, mock_fetch_value):
        """Test has_users returns True when users exist."""
        mock_fetch_value.return_value = 1

        repo = UserRepository()
        assert repo.has_users() is True

    @patch("api.auth.fetch_value")
    def test_has_users_without_users(self, mock_fetch_value):
        """Test has_users returns False when no users exist."""
        mock_fetch_value.return_value = None

        repo = UserRepository()
        assert repo.has_users() is False

    @patch("api.auth.execute")
    def test_create_or_update_user_new_user(self, mock_execute):
        """Test creating a new user."""
        repo = UserRepository()
        repo.create_or_update_user(
            username="newuser",
            hashed_password="stored_hash_value",
            user_email="new@example.com",
            user_full_name="New User",
            is_disabled=False,
        )

        mock_execute.assert_called_once()
        call_args = mock_execute.call_args[0]
        assert "INSERT INTO user_credentials" in call_args[0]
        assert call_args[1][0] == "newuser"
        assert call_args[1][3] == "stored_hash_value"

    @patch("api.auth.execute")
    def test_create_or_update_user_disabled(self, mock_execute):
        """Test creating a disabled user."""
        repo = UserRepository()
        repo.create_or_update_user(username="disableduser", hashed_password="stored_hash_value", is_disabled=True)

        call_args = mock_execute.call_args[0]
        assert call_args[1][4] == 1  # disabled flag

    @patch("api.auth.execute")
    def test_create_or_update_user_minimal_fields(self, mock_execute):
        """Test creating user with only required fields."""
        repo = UserRepository()
        repo.create_or_update_user(username="minimaluser", hashed_password="stored_hash_value")

        call_args = mock_execute.call_args[0]
        assert call_args[1][0] == "minimaluser"
        assert call_args[1][1] is None  # email
        assert call_args[1][2] is None  # full_name


class TestAuthentication:
    """Test user authentication functions."""

    @patch("api.auth.get_user")
    @patch("api.auth.verify_password")
    def test_authenticate_user_success(self, mock_verify, mock_get_user):
        """Test successful user authentication."""
        mock_user = UserInDB(username="testuser", hashed_password="stored_hash_value", disabled=False)
        mock_get_user.return_value = mock_user
        mock_verify.return_value = True

        result = authenticate_user("testuser", "correct_secret_value")

        assert result is not False
        assert isinstance(result, UserInDB)
        assert result.username == "testuser"

    @patch("api.auth.get_user")
    def test_authenticate_user_nonexistent(self, mock_get_user):
        """Test authentication with non-existent user."""
        mock_get_user.return_value = None

        result = authenticate_user("nonexistent", "secret_value")

        assert result is False

    @patch("api.auth.get_user")
    @patch("api.auth.verify_password")
    def test_authenticate_user_wrong_secret(self, mock_verify, mock_get_user):
        """Test authentication with wrong secret."""
        mock_user = UserInDB(username="testuser", hashed_password="stored_hash_value", disabled=False)
        mock_get_user.return_value = mock_user
        mock_verify.return_value = False

        result = authenticate_user("testuser", "wrong_secret_value_at_least_32_bytes_long")

        assert result is False

    @patch("api.auth.get_user")
    @patch("api.auth.verify_password")
    def test_authenticate_disabled_user(self, mock_verify, mock_get_user):
        """Test authentication of disabled user."""
        mock_user = UserInDB(username="testuser", hashed_password="stored_hash_value", disabled=True)
        mock_get_user.return_value = mock_user
        mock_verify.return_value = True

        # Authentication should succeed, but user will be disabled
        result = authenticate_user("testuser", "correct_secret_value")

        assert isinstance(result, UserInDB)
        assert result.disabled is True


class TestJWTTokens:
    """Test JWT token creation and validation."""

    def test_create_access_token_basic(self):
        """Test creating a basic access token."""
        data = {"sub": "testuser"}
        token = create_access_token(data)

        assert token is not None
        assert isinstance(token, str)
        assert len(token) > 0

    def test_create_access_token_with_expiry(self):
        """Test creating token with custom expiry."""
        data = {"sub": "testuser"}
        expires_delta = timedelta(minutes=15)
        token = create_access_token(data, expires_delta)

        # Decode to verify expiry was set
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        assert "exp" in payload
        assert "sub" in payload
        assert payload["sub"] == "testuser"

    def test_create_access_token_includes_all_data(self):
        """Test that token includes all provided data."""
        data = {"sub": "testuser", "custom_field": "custom_value", "another_field": 123}
        token = create_access_token(data)

        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        assert payload["sub"] == "testuser"
        assert payload["custom_field"] == "custom_value"
        assert payload["another_field"] == 123

    def test_token_can_be_decoded(self):
        """Test that created token can be decoded with correct secret."""
        data = {"sub": "testuser"}
        token = create_access_token(data)

        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        assert payload["sub"] == "testuser"

    def test_token_cannot_be_decoded_with_wrong_secret(self):
        """Test that token cannot be decoded with wrong secret."""
        data = {"sub": "testuser"}
        token = create_access_token(data)

        with pytest.raises(InvalidTokenError):
            jwt.decode(token, "wrong_secret_at_least_32_bytes_long", algorithms=[ALGORITHM])

    def test_token_expiration(self):
        """Test that token includes expiration time."""
        data = {"sub": "testuser"}
        token = create_access_token(data, timedelta(minutes=30))

        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        assert "exp" in payload
        assert payload["exp"] > 0


class TestGetCurrentUser:
    """Test get_current_user dependency."""

    @patch("api.auth.get_user")
    async def test_get_current_user_valid_token(self, mock_get_user):
        """Test get_current_user with valid token."""
        mock_user = UserInDB(username="testuser", hashed_password="stored_hash_value", disabled=False)
        mock_get_user.return_value = mock_user

        # Create valid token
        token = create_access_token({"sub": "testuser"})

        user = await get_current_user(token)

        assert user is not None
        assert user.username == "testuser"

    async def test_get_current_user_invalid_token(self):
        """Test get_current_user with invalid token."""
        with pytest.raises(HTTPException) as exc_info:
            await get_current_user("invalid_token")

        assert exc_info.value.status_code == 401
        assert "Could not validate credentials" in exc_info.value.detail

    async def test_get_current_user_expired_token(self):
        """Test get_current_user with expired token."""
        # Create token that expires immediately
        token = create_access_token({"sub": "testuser"}, timedelta(seconds=-1))

        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(token)

        assert exc_info.value.status_code == 401
        assert "expired" in exc_info.value.detail.lower()

    @patch("api.auth.get_user")
    async def test_get_current_user_no_username(self, mock_get_user):
        """Test get_current_user with token missing username."""
        token = create_access_token({"other_field": "value"})

        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(token)

        assert exc_info.value.status_code == 401

    @patch("api.auth.get_user")
    async def test_get_current_user_nonexistent_user(self, mock_get_user):
        """Test get_current_user when user doesn't exist in DB."""
        mock_get_user.return_value = None
        token = create_access_token({"sub": "nonexistent"})

        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(token)

        assert exc_info.value.status_code == 401


class TestGetCurrentActiveUser:
    """Test get_current_active_user dependency."""

    async def test_get_current_active_user_active(self):
        """Test getting active user."""
        user = User(username="testuser", disabled=False)

        result = await get_current_active_user(user)

        assert result == user

    async def test_get_current_active_user_disabled(self):
        """Test that disabled user raises exception."""
        user = User(username="testuser", disabled=True)

        with pytest.raises(HTTPException):
            await get_current_active_user(user)

    def test_algorithm_is_hs256(self):
        """Test that ALGORITHM is set to HS256."""
        assert ALGORITHM == "HS256"

    def test_access_token_expire_minutes_is_set(self):
        """Test that ACCESS_TOKEN_EXPIRE_MINUTES is set."""
        assert ACCESS_TOKEN_EXPIRE_MINUTES is not None
        assert isinstance(ACCESS_TOKEN_EXPIRE_MINUTES, int)
        assert ACCESS_TOKEN_EXPIRE_MINUTES > 0


class TestEdgeCases:
    """Test edge cases and boundary conditions."""

    def test_empty_username(self):
        """Test handling of empty username."""
        with patch("api.auth.fetch_one") as mock_fetch:
            mock_fetch.return_value = None
            repo = UserRepository()
            user = repo.get_user("")
            assert user is None

    def test_very_long_secret(self):
        """Test hashing very long secret."""
        long_secret = "a" * 10000

        # passlib has a maximum secret size limit (typically 4096 bytes)
        # This test verifies we handle extremely long values appropriately
        with pytest.raises(PasswordSizeError):
            get_password_hash(long_secret)

    def test_special_characters_in_secret(self):
        """Test secret with special characters."""
        special_secret = "special_secret_value"
        hashed = get_password_hash(special_secret)

        assert verify_password(special_secret, hashed) is True

    def test_unicode_in_username(self):
        """Test handling unicode characters in username."""
        with patch("api.auth.fetch_one") as mock_fetch:
            mock_fetch.return_value = {
                "username": "用户",
                "email": "test@example.com",
                "full_name": "Unicode User",
                "hashed_password": "stored_hash_value",
                "disabled": 0,
            }
            repo = UserRepository()
            user = repo.get_user("用户")

            assert user is not None
            assert user.username == "用户"


class TestPublicUserEndpoint:
    """Test public user endpoint response model."""

    @pytest.mark.asyncio
    async def test_read_users_me_returns_public_user_without_hashed_password(self):
        """Test current-user route returns public user data only."""
        from api.routers.auth import read_users_me

        current_user = UserInDB(
            username="testuser",
            email="test@example.com",
            full_name="Test User",
            disabled=False,
            hashed_password="stored_hash_value",
        )
        request = Request({"type": "http", "method": "GET", "path": "/api/users/me", "headers": []})

        response = await read_users_me(
            request=request,
            current_user=current_user,
        )

        dumped = response.model_dump()
        assert dumped == {
            "username": "testuser",
            "email": "test@example.com",
            "full_name": "Test User",
            "disabled": False,
            "tenant_id": "default",
        }
        assert "hashed_password" not in dumped
        assert isinstance(response, UserPublic)
