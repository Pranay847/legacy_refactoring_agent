"""
Tests for extracting the source and context that service generation relies on.
"""

import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import generate_services
from generate_services import (
    build_prompt,
    collect_source_for_cluster,
    gather_dependency_context,
    get_function_source_python,
)
from ingester import scan_repo

BILLING = textwrap.dedent('''
    from dataclasses import dataclass
    from decimal import Decimal
    import smtplib

    TAX_RATE = Decimal("0.10")

    class Priced:
        currency = "USD"

    @dataclass
    class Invoice(Priced):
        """An invoice."""
        amount: Decimal

        # Tax is charged on every invoice.
        def tax(self):
            return self.amount * TAX_RATE

        @property
        def total(self):
            return self.amount + self.tax()

        @classmethod
        def of(cls, amount):
            return cls(Decimal(amount))

        def email(self, address):
            return smtplib.SMTP().sendmail("billing", address, str(self.total))

    class Receipt:
        def total(self):
            return "receipt"

    def double(value):
        return value * 2
''')


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "billing.py").write_text(BILLING)
    return str(tmp_path)


def cluster(*names):
    return {"members": [{"function": f"billing.{name}", "module": "billing"} for name in names]}


class TestFunctionSource:

    def test_method_with_decorator_is_dedented(self):
        assert get_function_source_python(BILLING, "Invoice.total") == (
            "@property\ndef total(self):\n    return self.amount + self.tax()"
        )

    def test_same_method_name_in_another_class(self):
        assert '"receipt"' in get_function_source_python(BILLING, "Receipt.total")

    def test_plain_and_nested_functions(self):
        source = "def outer():\n    def inner():\n        return 1\n    return inner()\n"
        assert get_function_source_python(source, "outer") == source.rstrip()
        assert get_function_source_python(source, "outer.inner") == "def inner():\n    return 1"

    def test_property_includes_its_setter(self):
        source = textwrap.dedent("""
            class A:
                @property
                def x(self): return self._x
                @x.setter
                def x(self, value): self._x = value
        """)
        found = get_function_source_python(source, "A.x")
        assert "return self._x" in found and "self._x = value" in found

    @pytest.mark.parametrize("name", ["missing", "Invoice.missing", "Missing.total", "Invoice"])
    def test_unknown_name(self, name):
        assert get_function_source_python(BILLING, name) is None

    def test_every_scanned_function_has_source(self, repo):
        members = [{"function": fn.qualified, "module": fn.module} for fn in scan_repo(repo)]
        assert set(collect_source_for_cluster({"members": members}, repo)) == {
            "billing.Invoice.tax", "billing.Invoice.total", "billing.Invoice.of",
            "billing.Invoice.email", "billing.Receipt.total", "billing.double",
        }


class TestBuildPrompt:

    def test_special_methods_are_not_listed_for_endpoints(self):
        prompt = build_prompt("cluster_0", "shop", {
            "shop.Stock.__init__": "def __init__(self): ...", "shop.Stock.total": "def total(self): ...",
        })
        assert "# --- shop.Stock.total ---" in prompt
        assert "__init__" not in prompt

    def test_cluster_of_only_special_methods_is_still_listed(self):
        assert "# --- a.B.__call__ ---" in build_prompt("cluster_0", "a", {"a.B.__call__": "..."})


class TestMethodContext:

    def test_context_is_enough_to_run_the_method(self, repo):
        namespace = {}
        exec(gather_dependency_context(cluster("Invoice.total", "Invoice.of"), repo), namespace)
        assert namespace["Invoice"].of("50").total == 55

    def test_leaves_out_what_the_method_does_not_use(self, repo):
        context = gather_dependency_context(cluster("Invoice.total"), repo)
        assert "def tax" in context            # called by total
        assert "class Priced" in context       # base class
        assert "# Tax is charged" in context   # comments survive
        assert "def email" not in context
        assert "smtplib" not in context        # only email needed it
        assert "class Receipt" not in context

    def test_keeps_methods_used_by_other_functions_in_the_cluster(self, tmp_path):
        (tmp_path / "billing.py").write_text(textwrap.dedent("""
            class Mailer:
                def connect(self): return "connected"
                def send(self): return "sent"
                def close(self): return "closed"

            def notify(mailer):
                return mailer.send()
        """))
        context = gather_dependency_context(cluster("Mailer.connect", "notify"), str(tmp_path))
        assert "def send" in context
        assert "def close" not in context

    def test_plain_function_context_is_unaffected(self, repo):
        assert gather_dependency_context(cluster("double"), repo) == ""

    def test_class_is_kept_when_context_is_cut(self, tmp_path, monkeypatch):
        padding = "\n".join(f"SETTING_{i} = {i}" for i in range(50))
        (tmp_path / "billing.py").write_text(
            f"{padding}\nclass Report:\n    def build(self):\n        return ["
            + ", ".join(f"SETTING_{i}" for i in range(50)) + "]\n"
        )
        whole = gather_dependency_context(cluster("Report.build"), str(tmp_path))
        monkeypatch.setattr(generate_services, "MAX_CONTEXT_CHARS", 800)
        context = gather_dependency_context(cluster("Report.build"), str(tmp_path))

        class_source = whole[whole.index("class Report:"):]
        assert context.endswith(class_source)     # last in the file, still complete
        assert context.startswith("SETTING_0 = 0")
        assert "context truncated" in context
        assert len(context) < 850 < len(whole)

    def test_oversized_class_is_cut_to_the_limit(self, repo, monkeypatch):
        monkeypatch.setattr(generate_services, "MAX_CONTEXT_CHARS", 100)
        context = gather_dependency_context(cluster("Invoice.total"), repo)
        assert len(context) < 150 and context.endswith("context truncated)")
