import pytest

from jobs.filters import _covers, _grad_statement


@pytest.mark.parametrize("text, eligible", [
    ("Must be graduating in December 2026 or Spring 2027", False),
    ("Must be graduating in December 2027 or Spring 2028", True),
    ("Must be planning on graduating in 2028.", False),
    ("Expected to graduate in 2027 with a CS degree", True),
    ("Intended for students graduating in 2027 or later.", True),
    ("Currently enrolled and graduating by summer 2026", False),
    ("Graduating by June 2028", True),
    ("Graduating between September 2027 and June 2028", True),
    ("Graduation date between May 2026 and August 2026", False),
    ("Graduating in Spring 2027", False),
    ("Class of 2027", True),
])
def test_graduation_window_against_december_2027(text, eligible):
    statement = _grad_statement(text)
    assert statement is not None
    assert _covers(*statement, (2027, 12)) is eligible
