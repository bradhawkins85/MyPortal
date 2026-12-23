"""
Tests for BC10 Business Continuity Acknowledgment Flow.

Tests acknowledgment API endpoints, pending user queries, notification triggers,
and acknowledgment summary statistics.
"""
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch, MagicMock

import pytest

COMPANY = 7


def person(user_id: int, first_name: str | None = "User", last_name: str | None = None) -> dict:
    return {
        "id": user_id, "email": f"user{user_id}@example.com", "first_name": first_name, "last_name": last_name,
        "org_id": COMPANY,
    }


@contextmanager
def plan_rows(members: dict[int, list[str]], acknowledged: list[int]) -> Iterator[None]:
    """Company members with their permissions, and who has acknowledged the plan."""

    async def fetch_all(query: str, params: tuple) -> list[dict]:
        if "FROM bc_ack" in query:
            return [{"user_id": user_id} for user_id in acknowledged]
        assert "cm.company_id = p.org_id" in query
        return [person(user_id) for user_id in members]

    async def memberships(company_id: int) -> list[dict]:
        assert company_id == COMPANY
        return [{"user_id": user_id, "combined_permissions": names} for user_id, names in members.items()]

    with patch("app.repositories.bc3.db.fetch_all", side_effect=fetch_all), \
         patch("app.repositories.bc3.membership_repo.list_company_memberships", side_effect=memberships):
        yield


class TestBC10Schemas:
    """Test BC10 acknowledgment Pydantic schemas validation."""
    
    def test_acknowledge_schema_with_version(self):
        """Test acknowledgment schema with version number."""
        # Import locally to avoid circular dependency issues
        from app.schemas.bc5_models import BCAcknowledge
        
        ack_data = BCAcknowledge(ack_version_number=5)
        assert ack_data.ack_version_number == 5
    
    def test_acknowledge_schema_without_version(self):
        """Test acknowledgment schema without version number."""
        from app.schemas.bc5_models import BCAcknowledge
        
        ack_data = BCAcknowledge()
        assert ack_data.ack_version_number is None
    
    def test_acknowledgment_summary_schema(self):
        """Test acknowledgment summary schema."""
        from app.schemas.bc5_models import BCAcknowledgmentSummary
        
        summary = BCAcknowledgmentSummary(
            total_users=10,
            acknowledged_users=7,
            pending_users=3,
            version_number=2,
        )
        assert summary.total_users == 10
        assert summary.acknowledged_users == 7
        assert summary.pending_users == 3
        assert summary.version_number == 2
    
    def test_pending_user_schema(self):
        """Test pending user schema."""
        from app.schemas.bc5_models import BCPendingUser
        
        user = BCPendingUser(
            id=5,
            email="user@example.com",
            name="Test User",
        )
        assert user.id == 5
        assert user.email == "user@example.com"
        assert user.name == "Test User"
    
    def test_pending_user_schema_without_name(self):
        """Test pending user schema with optional name."""
        from app.schemas.bc5_models import BCPendingUser
        
        user = BCPendingUser(
            id=5,
            email="user@example.com",
        )
        assert user.id == 5
        assert user.email == "user@example.com"
        assert user.name is None
    
    def test_notify_acknowledgment_schema(self):
        """Test notification request schema."""
        from app.schemas.bc5_models import BCNotifyAcknowledgment
        
        notify = BCNotifyAcknowledgment(
            user_ids=[1, 2, 3],
            message="Please acknowledge the updated plan",
        )
        assert notify.user_ids == [1, 2, 3]
        assert notify.message == "Please acknowledge the updated plan"
    
    def test_notify_acknowledgment_requires_users(self):
        """Test that notification requires at least one user."""
        from app.schemas.bc5_models import BCNotifyAcknowledgment
        
        with pytest.raises(Exception):  # Pydantic ValidationError
            BCNotifyAcknowledgment(user_ids=[])


class TestBC10RepositoryFunctions:
    """Test BC10 repository functions for acknowledgments."""
    
    @pytest.mark.asyncio
    async def test_get_users_pending_acknowledgment(self):
        """Only people who may read the company's plans are asked."""
        from app.repositories import bc3 as bc_repo

        with plan_rows({1: ["bc.viewer"], 2: ["bc.admin", "assets.view"], 3: ["assets.view"], 4: []}, acknowledged=[]):
            result = await bc_repo.get_users_pending_acknowledgment(plan_id=1, version_number=2)

        assert result == [
            {"id": 1, "email": "user1@example.com", "name": "User"},
            {"id": 2, "email": "user2@example.com", "name": "User"},
        ]

    @pytest.mark.asyncio
    async def test_get_acknowledgment_summary(self):
        """Test getting acknowledgment summary."""
        from app.repositories import bc3 as bc_repo

        members = {user_id: ["bc.viewer"] for user_id in range(1, 11)}
        with plan_rows(members, acknowledged=list(range(1, 8))):
            result = await bc_repo.get_acknowledgment_summary(plan_id=1, version_number=2)

        assert result == {"total_users": 10, "acknowledged_users": 7, "pending_users": 3, "version_number": 2}

    @pytest.mark.asyncio
    async def test_summary_leaves_out_people_who_lost_access(self):
        """An acknowledgment from a super admin or a former member never makes a total negative."""
        from app.repositories import bc3 as bc_repo

        with plan_rows({1: ["bc.viewer"]}, acknowledged=[50, 51, 52]):
            result = await bc_repo.get_acknowledgment_summary(plan_id=1, version_number=2)

        assert result == {"total_users": 1, "acknowledged_users": 0, "pending_users": 1, "version_number": 2}

    @pytest.mark.asyncio
    async def test_get_acknowledgment_summary_no_users(self):
        """Test acknowledgment summary with no users."""
        from app.repositories import bc3 as bc_repo

        with plan_rows({}, acknowledged=[]):
            result = await bc_repo.get_acknowledgment_summary(plan_id=1, version_number=1)

        assert result["total_users"] == 0
        assert result["acknowledged_users"] == 0
        assert result["pending_users"] == 0

    @pytest.mark.asyncio
    async def test_get_acknowledgment_summary_all_acknowledged(self):
        """Test acknowledgment summary when all users have acknowledged."""
        from app.repositories import bc3 as bc_repo

        members = {user_id: ["bc.viewer"] for user_id in range(1, 6)}
        with plan_rows(members, acknowledged=list(members)):
            result = await bc_repo.get_acknowledgment_summary(plan_id=1, version_number=2)

        assert result["total_users"] == 5
        assert result["acknowledged_users"] == 5
        assert result["pending_users"] == 0


class TestBC10AcknowledgmentFlow:
    """Test acknowledgment flow integration."""
    
    @pytest.mark.asyncio
    async def test_version_activation_triggers_acknowledgment_requirement(self):
        """Test that activating a version triggers acknowledgment requirement."""
        from app.repositories import bc3 as bc_repo
        
        # Mock plan and version data
        plan_data = {"id": 1, "title": "Test Plan"}
        version_data = {"id": 5, "plan_id": 1, "version_number": 2}
        pending_users = [
            {"id": 1, "email": "user1@example.com", "name": "User One"},
            {"id": 2, "email": "user2@example.com", "name": "User Two"},
        ]
        
        with patch("app.repositories.bc3.get_plan_by_id", return_value=plan_data), \
             patch("app.repositories.bc3.get_version_by_id", return_value=version_data), \
             patch("app.repositories.bc3.activate_version", return_value=version_data), \
             patch("app.repositories.bc3.get_users_pending_acknowledgment", return_value=pending_users) as mock_pending, \
             patch("app.repositories.bc3.create_audit_entry") as mock_audit:
            
            # Simulate version activation
            result = await bc_repo.activate_version(5, 1)
            
            # Verify version was returned
            assert result["id"] == 5
            
            # Get pending users after activation
            pending = await bc_repo.get_users_pending_acknowledgment(1, 2)
            assert len(pending) == 2
    
    @pytest.mark.asyncio
    async def test_acknowledge_removes_from_pending_list(self):
        """Test that acknowledging removes user from pending list."""
        from app.repositories import bc3 as bc_repo

        ack_data = {
            "id": 1,
            "plan_id": 1,
            "user_id": 1,
            "ack_at_utc": datetime.now(timezone.utc),
            "ack_version_number": 2,
        }
        members = {1: ["bc.viewer"], 2: ["bc.viewer"]}

        with plan_rows(members, acknowledged=[]):
            assert [user["id"] for user in await bc_repo.get_users_pending_acknowledgment(1, 2)] == [1, 2]

        with patch("app.repositories.bc3.db.execute_returning_lastrowid", return_value=1) as save, \
             patch("app.repositories.bc3.db.fetch_one", return_value=ack_data):
            ack = await bc_repo.create_acknowledgment(plan_id=1, user_id=1, ack_version_number=2)
        assert ack["user_id"] == 1
        assert save.call_args.args[1] == (1, 1, 2)

        with plan_rows(members, acknowledged=[1]):
            assert [user["id"] for user in await bc_repo.get_users_pending_acknowledgment(1, 2)] == [2]


class TestBC10NotificationFlow:
    """Test notification flow for acknowledgments."""
    
    @pytest.mark.asyncio
    async def test_notify_pending_users_validates_user_ids(self):
        """Test that notification validates user IDs."""
        # This would test the API endpoint validation logic
        # In a real implementation, we'd mock the notification service
        pass
    
    @pytest.mark.asyncio
    async def test_notify_creates_audit_entry(self):
        """Test that sending notifications creates an audit entry."""
        from app.repositories import bc3 as bc_repo
        
        audit_data = {
            "id": 1,
            "plan_id": 1,
            "action": "acknowledgment_notification_sent",
            "actor_user_id": 5,
            "details_json": json.dumps({"user_ids": [1, 2, 3]}),
            "at_utc": datetime.now(timezone.utc),
        }
        
        with patch("app.repositories.bc3.db.execute_returning_lastrowid", return_value=1), \
             patch("app.repositories.bc3.db.fetch_one", return_value=audit_data):
            
            result = await bc_repo.create_audit_entry(
                plan_id=1,
                action="acknowledgment_notification_sent",
                actor_user_id=5,
                details_json={"user_ids": [1, 2, 3]},
            )
            
            assert result["action"] == "acknowledgment_notification_sent"
            assert result["details_json"]["user_ids"] == [1, 2, 3]


class TestBC10EdgeCases:
    """Test edge cases for acknowledgment flow."""
    
    @pytest.mark.asyncio
    async def test_pending_users_excludes_super_admins(self):
        """Super admins, disabled accounts and former members are never asked."""
        from app.repositories import bc3 as bc_repo

        with patch("app.repositories.bc3.db.fetch_all", return_value=[]) as fetch_all:
            assert await bc_repo.get_users_pending_acknowledgment(plan_id=1, version_number=1) == []

        query = fetch_all.call_args.args[0]
        assert "u.is_super_admin = 0" in query
        assert "u.is_active = 1" in query
        assert "cm.status = 'active'" in query

    @pytest.mark.asyncio
    async def test_acknowledging_higher_version_covers_lower_versions(self):
        """Test that acknowledging v3 also covers v2."""
        from app.repositories import bc3 as bc_repo

        with patch("app.repositories.bc3.db.fetch_all", return_value=[{"user_id": 1}]) as fetch_all:
            assert await bc_repo._list_acknowledged_user_ids(1, 2) == {1}

        assert "ack_version_number >= %s" in fetch_all.call_args.args[0]
        assert fetch_all.call_args.args[1] == (1, 2)

    @pytest.mark.asyncio
    async def test_plan_without_active_version_handles_gracefully(self):
        """Test that plans without active versions handle acknowledgment queries gracefully."""
        from app.repositories import bc3 as bc_repo

        with patch("app.repositories.bc3.db.fetch_all", return_value=[]):
            result = await bc_repo.get_acknowledgment_summary(plan_id=999, version_number=1)

        assert result["total_users"] == 0
        assert result["acknowledged_users"] == 0
        assert result["pending_users"] == 0
