import pytest
from scripts import check_model_deprecations as check


def test_valid_deprecation_table():
    text = '''| Model | Release | Shutdown | Replacement |
| `active` | Jan 1, 2026 | No shutdown date announced | |
| `old` | Jan 1, 2026 | October 01, 2026 | `new` |'''
    result = check.parse_deprecations(text)
    assert result['active'] == (None, None, False)
    assert result['old'][0].isoformat() == '2026-10-01'
    assert result['old'][1] == 'new'


LIST_TABLE = '''{% table %}
  * Model
  * Release date
  * Shutdown date
  * Recommended replacement

  ---

  * `active`
  * September 2, 2026
  * No shutdown date announced
  * 

  ---

  * `routed`
  * August 13, 2026
  * N/A
  * `active` (`routed` is no longer available in Google AI Studio; the endpoint is not shutting down and automatically routes API requests to `active`)

  ---

  * `later`
  * June 17, 2025
  * December 1, 2026
  * `active` (`later` is no longer available in Google AI Studio; effective December 1, 2026, API requests to `later` will automatically route to `active`)
{% /table %}'''


def test_list_table_format():
    result = check.parse_deprecations(LIST_TABLE)
    assert result['active'] == (None, None, False)
    assert result['routed'] == (None, 'active', True)
    assert result['later'][0].isoformat() == '2026-12-01'
    assert result['later'][1:] == ('active', False)


def test_routed_model_in_use_fails(monkeypatch, capsys):
    monkeypatch.setattr(check.sys, 'argv', ['check_model_deprecations.py'])
    monkeypatch.setattr(check, 'models_in_use', lambda: ['active', 'routed'])
    monkeypatch.setattr(check, 'fetch_deprecations', lambda: check.parse_deprecations(LIST_TABLE))
    with pytest.raises(SystemExit) as exc:
        check.main()
    assert exc.value.code == 1
    assert 'routed is no longer available' in capsys.readouterr().out


@pytest.mark.parametrize('text', ['<html>Error</html>', '', '| `old` | release | TBD | `new` |'])
def test_document_drift_is_not_healthy(text):
    with pytest.raises(ValueError):
        check.parse_deprecations(text)


def test_missing_model_dry_run_fails(monkeypatch):
    monkeypatch.setattr(check.sys, 'argv', ['check_model_deprecations.py', '--dry-run'])
    monkeypatch.setattr(check, 'models_in_use', lambda: ['missing'])
    monkeypatch.setattr(check, 'fetch_deprecations', lambda: {'other': (None, None)})
    with pytest.raises(SystemExit) as exc:
        check.main()
    assert exc.value.code == 1


def test_cli_dry_run_network_failure_exits_nonzero(monkeypatch):
    import runpy
    from unittest.mock import Mock
    monkeypatch.setattr(check.sys, 'argv', ['check_model_deprecations.py', '--dry-run'])
    monkeypatch.setattr(check.urllib.request, 'urlopen', Mock(side_effect=OSError('offline test')))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(check.__file__, run_name='__main__')
    assert exc.value.code == 1
