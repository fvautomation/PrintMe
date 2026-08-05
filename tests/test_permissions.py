"""Role hierarchy. `requester < viewer < operator < admin`."""
from __future__ import annotations

import pytest

from auth.models import ADMIN, OPERATOR, REQUESTER, ROLES, VIEWER
from auth.permissions import ROLE_ORDER, require_admin, require_role, role_at_least


def test_all_four_roles_registered():
    assert set(ROLES) == {ADMIN, OPERATOR, VIEWER, REQUESTER}
    assert ROLE_ORDER == (REQUESTER, VIEWER, OPERATOR, ADMIN)


@pytest.mark.parametrize("role,minimum,expected", [
    (ADMIN, ADMIN, True), (ADMIN, OPERATOR, True), (ADMIN, VIEWER, True), (ADMIN, REQUESTER, True),
    (OPERATOR, ADMIN, False), (OPERATOR, OPERATOR, True), (OPERATOR, VIEWER, True), (OPERATOR, REQUESTER, True),
    (VIEWER, ADMIN, False), (VIEWER, OPERATOR, False), (VIEWER, VIEWER, True), (VIEWER, REQUESTER, True),
    (REQUESTER, ADMIN, False), (REQUESTER, OPERATOR, False), (REQUESTER, VIEWER, False), (REQUESTER, REQUESTER, True),
])
def test_role_at_least_full_matrix(role, minimum, expected):
    assert role_at_least(role, minimum) is expected


@pytest.mark.parametrize("role", [None, "", "superuser", "Admin"])
def test_unknown_role_grants_nothing(role):
    """An unrecognised DB value must never grant access."""
    assert role_at_least(role, REQUESTER) is False


def test_unknown_minimum_is_a_programming_error():
    with pytest.raises(ValueError):
        role_at_least(ADMIN, "wizard")


def test_dependencies_are_tagged_with_their_minimum():
    assert require_admin.__printme_min_role__ == ADMIN
    assert require_role(VIEWER).__printme_min_role__ == VIEWER
