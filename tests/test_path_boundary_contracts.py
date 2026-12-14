from app.installer import confirm_token
from app.tools.safety import resolve_allowed_path


def test_owned_root_acknowledgment_is_exact_and_does_not_resolve(tmp_path):
    root = str(tmp_path / 'Jarvis Data')
    token, _ = confirm_token.issue_confirm_token([root])
    assert confirm_token.verify_confirm_token(token, [root]) is None
    assert confirm_token.verify_confirm_token(token, [root + '/']) is not None


def test_explicit_unc_scope_keeps_permitted_document():
    path = resolve_allowed_path(r'\\fileserver\team\case\notes.txt', [r'\\fileserver\team\case'])
    assert path.name == 'notes.txt'
