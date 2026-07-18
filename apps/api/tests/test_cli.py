import json
import subprocess
import sys

import httpx
import pytest

from llmstxt_core.fetch import CrawlLimits
from llmstxt_core.pipeline import main
from test_discover import routed_fetcher

_HTML = "<html><head><title>Acme Docs</title></head><body><p>hello world content here</p></body></html>"


def _local_fetcher():
    routes = {
        "site.test/": httpx.Response(200, text=_HTML, headers={"content-type": "text/html"}),
    }
    return routed_fetcher(routes, CrawlLimits(politeness_delay=0, page_cap=5))


def test_main_prints_llms_txt_and_exits_zero(capsys):
    code = main(["https://site.test"], fetcher=_local_fetcher())
    captured = capsys.readouterr()
    assert code == 0
    # llms.txt on stdout, diagnostics on stderr
    assert captured.out.startswith("# ")
    assert "succeeded" in captured.err


def test_main_json_mode_and_bare_host_prefixing(capsys):
    code = main(["site.test", "--json"], fetcher=_local_fetcher())
    captured = capsys.readouterr()
    assert code == 0
    decoded = json.loads(captured.out)
    assert decoded["outcome"] == "succeeded"
    assert decoded["text"].startswith("# ")


def test_main_maps_failure_to_exit_code(capsys):
    routes = {
        "site.test/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /"),
    }
    code = main(["https://site.test"], fetcher=routed_fetcher(routes, CrawlLimits(politeness_delay=0)))
    captured = capsys.readouterr()
    assert code == 3
    assert captured.out == ""
    assert "robots_disallowed" in captured.err


def test_json_mode_emits_failure_shape(capsys):
    routes = {
        "site.test/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /"),
    }
    code = main(["https://site.test", "--json"], fetcher=routed_fetcher(routes, CrawlLimits(politeness_delay=0)))
    decoded = json.loads(capsys.readouterr().out)
    assert code == 3
    assert decoded["outcome"] == "robots_disallowed"
    assert decoded["manifest"] is None and decoded["report"] is None


def test_max_pages_zero_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as excinfo:
        main(["--max-pages", "0", "https://site.test"])
    assert excinfo.value.code == 2
    assert "at least 1" in capsys.readouterr().err


def test_non_http_scheme_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as excinfo:
        main(["ftp://site.test"])
    assert excinfo.value.code == 2
    assert "unsupported scheme" in capsys.readouterr().err


def test_scheme_in_query_string_still_gets_https_prefix(capsys):
    # "://" appears only inside the query, so the argument is a bare host and
    # gets the https prefix rather than being parsed as some other scheme.
    code = main(["site.test/?next=https://other.test"], fetcher=_local_fetcher())
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out.startswith("# ")


def test_malformed_ipv6_url_exits_unreachable(capsys):
    # A malformed IPv6 root maps to unreachable (exit 4) with no traceback,
    # never a usage error or an uncaught crash.
    code = main(["https://[::1", "--json"], fetcher=_local_fetcher())
    captured = capsys.readouterr()
    assert code == 4
    decoded = json.loads(captured.out)
    assert decoded["outcome"] == "unreachable"


def test_cli_help_exits_zero_as_installed_module():
    result = subprocess.run(
        [sys.executable, "-m", "llmstxt_core.pipeline", "--help"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "usage" in result.stdout.lower()
