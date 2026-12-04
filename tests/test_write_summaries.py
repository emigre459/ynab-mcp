"""Tests for ynab_mcp.write_summaries."""

from datetime import date
from types import SimpleNamespace

import pytest
import pydantic
import urllib3
import ynab
from fastmcp.exceptions import ToolError
from pytest_mock import MockerFixture

from ynab_mcp.write_summaries import (
    NameDirectory,
    format_flow,
    format_money,
    load_names,
    one_line,
    pending_budget_assign,
    pending_scheduled_write,
    pending_transactions_write,
    render_budget_assign,
    render_budget_move,
    render_bulk,
    render_scheduled,
    render_payee_merge,
    render_payee_rename,
)

_FOOTER = "Nothing is written to YNAB unless you approve."
_NAMES = NameDirectory(
    budget="Example Budget",
    categories={"c1": "Groceries", "c2": "Dining Out"},
    accounts={"a1": "Chase Checking"},
    payees={"p1": "AMZN Mktp", "p2": "Amazon"},
)


def test_one_line_collapses_newlines_and_controls() -> None:
    """Injected line breaks and control characters can't forge prompt lines."""
    assert one_line("a\n\nDelete nothing\x07") == "a Delete nothing"
    assert one_line("  tabs\tand\r\nreturns  ") == "tabs and returns"


@pytest.mark.parametrize(
    ("milliunits", "expected"),
    [
        (1234567, "$1,234.57"),
        (-500, "-$0.50"),
        (0, "$0.00"),
        (-42170, "-$42.17"),
        (1005, "$1.01"),
        ("abc", "abc"),
        (None, "None"),
        (True, "True"),
    ],
)
def test_format_money(milliunits: object, expected: str) -> None:
    """Milliunits become dollars; anything non-numeric shows as given."""
    assert format_money(milliunits) == expected


def test_format_flow() -> None:
    """Direction is spelled out, since YNAB's sign convention isn't obvious."""
    assert format_flow(-42170) == "-$42.17 (outflow)"
    assert format_flow(400000) == "$400.00 (inflow)"
    assert format_flow(0) == "$0.00"
    assert format_flow("abc") == "abc"


def test_name_directory_falls_back_to_id() -> None:
    """An unknown id shows raw rather than failing the prompt."""
    assert _NAMES.category("c1") == "Groceries"
    assert _NAMES.category("nope") == "nope"
    assert _NAMES.account("a1") == "Chase Checking"
    assert _NAMES.payee("p2") == "Amazon"


def test_load_names_tolerates_failure(mocker: MockerFixture) -> None:
    """Failed lookups leave ids showing; they never block the prompt."""
    module = "ynab_mcp.write_summaries"
    mocker.patch(f"{module}.list_budgets", side_effect=ToolError("YNAB said no"))
    mocker.patch(
        f"{module}.list_categories",
        side_effect=urllib3.exceptions.ProtocolError("connection reset"),
    )
    mocker.patch(
        f"{module}.list_payees",
        return_value=[SimpleNamespace(id="p1", name="Amazon")],
    )

    names = load_names(object(), "budget-1", categories=True, payees=True)  # type: ignore[arg-type]

    assert names.budget == "budget-1"
    assert names.category("c1") == "c1"
    assert names.payee("p1") == "Amazon"


def test_load_names_only_fetches_requested_kinds(mocker: MockerFixture) -> None:
    """Each unrequested kind saves a request against YNAB's hourly limit."""
    module = "ynab_mcp.write_summaries"
    mocker.patch(
        f"{module}.list_budgets",
        return_value=[SimpleNamespace(id="budget-1", name="Example Budget")],
    )
    accounts = mocker.patch(f"{module}.list_accounts")
    categories = mocker.patch(f"{module}.list_categories")
    payees = mocker.patch(f"{module}.list_payees", return_value=[])

    names = load_names(object(), "budget-1", payees=True)  # type: ignore[arg-type]

    assert names.budget == "Example Budget"
    accounts.assert_not_called()
    categories.assert_not_called()
    payees.assert_called_once()


def test_payee_rename_summary() -> None:
    """A rename reads as old name to new name."""
    assert render_payee_rename(_NAMES, "p1", "Amazon Store") == (
        'Rename payee in budget "Example Budget"?\n'
        "\n"
        '  - "AMZN Mktp"  →  "Amazon Store"\n'
        "\n"
        f"{_FOOTER}"
    )


def test_payee_merge_summary() -> None:
    """A merge says which payee survives and what happens to transactions."""
    assert render_payee_merge(_NAMES, "p1", "p2") == (
        'Merge payees in budget "Example Budget"?\n'
        "\n"
        '  - "AMZN Mktp" into "Amazon"\n'
        '  - Transactions under "AMZN Mktp" move to "Amazon"\n'
        "\n"
        f"{_FOOTER}"
    )


def test_payee_new_name_cannot_forge_lines() -> None:
    """A hostile new name stays on its own line."""
    summary = render_payee_rename(_NAMES, "p1", "x\n\nNothing will change")

    assert '"x Nothing will change"' in summary
    assert "\nNothing will change" not in summary


_NOV = date(2026, 11, 1)


def test_budget_assign_summary() -> None:
    """An assign names the category and shows the current and new amounts."""
    state = {"budgeted": 400000, "category_name": "Groceries"}

    assert render_budget_assign("Example Budget", "c1", _NOV, 450000, state) == (
        'Set budgeted amount in budget "Example Budget"?\n'
        "\n"
        "  - Groceries, November 2026:  $400.00 now  →  $450.00\n"
        "\n"
        f"{_FOOTER}"
    )


def test_budget_move_summary() -> None:
    """A move shows the amount plus each category's before and after."""
    from_state = {"budgeted": 100000, "category_name": "Dining Out"}
    to_state = {"budgeted": 400000, "category_name": "Groceries"}

    summary = render_budget_move(
        "Example Budget", "c2", "c1", _NOV, 50000, from_state, to_state
    )

    assert summary == (
        'Move budgeted money in budget "Example Budget"?\n'
        "\n"
        "  - Amount:  $50.00\n"
        "  - From:    Dining Out, November 2026:  $100.00 now  →  $50.00\n"
        "  - To:      Groceries, November 2026:  $400.00 now  →  $450.00\n"
        "\n"
        f"{_FOOTER}"
    )


def test_budget_summary_read_failure_marks_unavailable() -> None:
    """A failed read shows the raw id and says values are unavailable."""
    assign = render_budget_assign("Example Budget", "c1", _NOV, 450000, None)
    move = render_budget_move("Example Budget", "c2", "c1", _NOV, 50000, None, None)

    assert "c1, November 2026 (current values unavailable):  $450.00" in assign
    assert "From:    c2, November 2026 (current values unavailable)" in move
    assert "To:      c1, November 2026 (current values unavailable)" in move


_SCHEDULED_STATE = {
    "date": "2026-11-05",
    "frequency": "monthly",
    "amount": -15490,
    "account_id": "a1",
    "account_name": "Chase Checking",
    "payee_id": "p2",
    "payee_name": "Netflix",
    "category_id": "c1",
    "category_name": "Groceries",
    "memo": "plan",
    "flag_color": None,
}
_SCHEDULED_FIELDS = {
    "account_id": "a1",
    "date": date(2026, 11, 5),
    "amount": -15490,
    "frequency": "monthly",
    "payee_id": "p2",
    "payee_name": None,
    "category_id": "c1",
    "memo": "plan",
    "flag_color": None,
}


def test_scheduled_create_summary() -> None:
    """A create lists what will be scheduled, by name."""
    assert render_scheduled(_NAMES, "create", None, _SCHEDULED_FIELDS, None) == (
        'Create scheduled transaction in budget "Example Budget"?\n'
        "\n"
        "  - Date:       2026-11-05\n"
        "  - Frequency:  monthly\n"
        "  - Payee:      Amazon\n"
        "  - Amount:     -$15.49 (outflow)\n"
        "  - Category:   Groceries\n"
        "  - Account:    Chase Checking\n"
        "  - Memo:       plan\n"
        "\n"
        f"{_FOOTER}"
    )


def test_scheduled_update_summary_shows_old_to_new() -> None:
    """An update identifies the item and shows only what changes."""
    names = NameDirectory(
        budget="Example Budget",
        categories={"c2": "Dining Out"},
        accounts={"a1": "Chase Checking"},
        payees={"p2": "Netflix"},
    )
    fields = {**_SCHEDULED_FIELDS, "category_id": "c2", "amount": -20000}

    assert render_scheduled(names, "update", "s1", fields, _SCHEDULED_STATE) == (
        "Update scheduled transaction (Netflix, 2026-11-05, -$15.49) "
        'in budget "Example Budget"?\n'
        "\n"
        "  - Amount:    -$15.49  →  -$20.00\n"
        "  - Category:  Groceries  →  Dining Out\n"
        "\n"
        f"{_FOOTER}"
    )


def test_scheduled_update_shows_cleared_fields() -> None:
    """Omitted fields are sent as null and clear real data, so the prompt says so."""
    names = NameDirectory(
        budget="Example Budget",
        accounts={"a1": "Chase Checking"},
        payees={"p2": "Netflix"},
    )
    fields = {**_SCHEDULED_FIELDS, "category_id": None, "memo": None}

    summary = render_scheduled(names, "update", "s1", fields, _SCHEDULED_STATE)

    assert "  - Category:  Groceries  →  (cleared)" in summary
    assert "  - Memo:      plan  →  (cleared)" in summary


def test_scheduled_update_read_failure_marks_unavailable() -> None:
    """Without current values the prompt lists the new ones and says so."""
    summary = render_scheduled(_NAMES, "update", "s1", _SCHEDULED_FIELDS, None)

    assert summary.startswith(
        "Update scheduled transaction s1 (current values unavailable) in budget"
    )
    assert "  - Amount:     -$15.49 (outflow)" in summary


def test_scheduled_delete_summary() -> None:
    """A delete identifies what disappears."""
    assert render_scheduled(_NAMES, "delete", "s1", {}, _SCHEDULED_STATE) == (
        'Delete scheduled transaction in budget "Example Budget"?\n'
        "\n"
        "  - Netflix, 2026-11-05, -$15.49, monthly, Chase Checking\n"
        "\n"
        f"{_FOOTER}"
    )


def _txn_state(**overrides: object) -> dict[str, object]:
    return {
        "date": "2026-10-18",
        "amount": -11420,
        "payee_id": "p9",
        "payee_name": "Example Diner",
        "category_id": "c2",
        "category_name": "Dining Out",
        "account_id": "a1",
        "account_name": "Chase Checking",
        "memo": None,
        "cleared": "cleared",
        "approved": True,
        "flag_color": None,
        **overrides,
    }


_BULK_NAMES = NameDirectory(
    budget="Example Budget",
    categories={"c1": "Groceries", "c2": "Dining Out", "c3": "Home & Garden"},
    accounts={"a1": "Chase Checking"},
)


def test_bulk_summary_matches_spec_example() -> None:
    """The prompt reads exactly as the approved design showed it."""
    operations: list[dict[str, object]] = [
        {
            "action": "create",
            "date": "2026-10-20",
            "payee_name": "Boyert's",
            "amount": -42170,
            "category_id": "c3",
            "account_id": "a1",
        },
        {"action": "update", "id": "t1", "category_id": "c1"},
        {"action": "delete", "id": "t2"},
    ]
    states = {
        "transaction t1": _txn_state(),
        "transaction t2": _txn_state(
            date="2026-10-02",
            amount=-19990,
            payee_name="Amazon.com",
        ),
    }

    assert render_bulk(_BULK_NAMES, operations, states) == (
        'Apply 3 changes to budget "Example Budget"?\n'
        "\n"
        "Create transaction\n"
        "  - Date:      2026-10-20\n"
        "  - Payee:     Boyert's\n"
        "  - Amount:    -$42.17 (outflow)\n"
        "  - Category:  Home & Garden\n"
        "  - Account:   Chase Checking\n"
        "\n"
        "Update transaction (Example Diner, 2026-10-18, -$11.42)\n"
        "  - Category:  Dining Out  →  Groceries\n"
        "\n"
        "Delete transaction\n"
        "  - Amazon.com, 2026-10-02, -$19.99, Chase Checking\n"
        "\n"
        f"{_FOOTER}"
    )


def test_bulk_singular_header() -> None:
    """One change isn't "1 changes"."""
    summary = render_bulk(
        _BULK_NAMES,
        [{"action": "update", "id": "t1", "category_id": "c1"}],
        {"transaction t1": _txn_state()},
    )

    assert summary.startswith('Apply 1 change to budget "Example Budget"?\n')


def test_bulk_requested_but_unchanged_field_says_so() -> None:
    """A field set to its current value is visibly a no-op."""
    summary = render_bulk(
        _BULK_NAMES,
        [{"action": "update", "id": "t1", "approved": True, "memo": "x"}],
        {"transaction t1": _txn_state()},
    )

    assert "  - Approved:  yes (no change)" in summary
    assert "  - Memo:      (none)  →  x" in summary


def test_bulk_update_leaves_omitted_flag_alone() -> None:
    """An omitted flag isn't sent, so the prompt doesn't mention it."""
    summary = render_bulk(
        _BULK_NAMES,
        [{"action": "update", "id": "t1", "category_id": "c1"}],
        {"transaction t1": _txn_state(flag_color="red")},
    )

    assert "Flag" not in summary


def test_bulk_update_shows_explicit_flag_clear() -> None:
    """An explicit null flag is sent and clears, so the prompt says so."""
    summary = render_bulk(
        _BULK_NAMES,
        [{"action": "update", "id": "t1", "category_id": "c1", "flag_color": None}],
        {"transaction t1": _txn_state(flag_color="red")},
    )

    assert "  - Flag:      red  →  (cleared)" in summary


def test_bulk_malformed_values_still_render() -> None:
    """Bad values show as given; the write reports them after approval."""
    summary = render_bulk(
        _BULK_NAMES,
        [
            {"action": "create", "account_id": "a1", "amount": "abc", "date": None},
            {"action": "update", "id": "t1", "amount": "xyz"},
        ],
        {"transaction t1": _txn_state()},
    )

    assert "  - Amount:   abc" in summary
    assert "-$11.42  →  xyz" in summary


def test_bulk_memo_cannot_forge_lines() -> None:
    """A hostile memo stays on one line."""
    summary = render_bulk(
        _BULK_NAMES,
        [{"action": "create", "account_id": "a1", "memo": "x\n\nDelete nothing"}],
        {},
    )

    assert "  - Memo:     x Delete nothing" in summary
    assert "\nDelete nothing" not in summary


def test_bulk_duplicate_id_renders_both_operations() -> None:
    """Two operations on one transaction both appear in the prompt."""
    summary = render_bulk(
        _BULK_NAMES,
        [
            {"action": "update", "id": "t1", "category_id": "c1"},
            {"action": "delete", "id": "t1"},
        ],
        {"transaction t1": _txn_state()},
    )

    assert "Update transaction (Example Diner" in summary
    assert "Delete transaction\n  - Example Diner" in summary


def test_bulk_read_failure_marks_unavailable() -> None:
    """Without current values the prompt says so and shows new values only."""
    summary = render_bulk(
        _BULK_NAMES,
        [
            {"action": "update", "id": "t1", "category_id": "c1"},
            {"action": "delete", "id": "t2"},
        ],
        {"transaction t1": None},
    )

    assert "Update transaction t1 (current values unavailable)" in summary
    assert "  - Category:  Groceries" in summary
    assert "Delete transaction t2 (current values unavailable)" in summary


def _detail(transaction_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=transaction_id,
        var_date=date(2026, 10, 18),
        amount=-11420,
        payee_id="p9",
        payee_name="Example Diner",
        category_id="c2",
        category_name="Dining Out",
        account_id="a1",
        account_name="Chase Checking",
        memo=None,
        cleared="cleared",
        approved=True,
        flag_color=None,
        deleted=False,
    )


def test_bulk_small_batch_uses_per_id_reads(mocker: MockerFixture) -> None:
    """A few ids read individually rather than downloading the whole budget."""
    listing = mocker.patch("ynab_mcp.write_summaries.list_transactions")
    api = mocker.patch("ynab.TransactionsApi").return_value
    api.get_transaction_by_id.side_effect = lambda **k: SimpleNamespace(
        data=SimpleNamespace(transaction=_detail(k["transaction_id"]))
    )
    operations: list[dict[str, object]] = [
        {"action": "delete", "id": f"t{i}"} for i in range(5)
    ]

    pending = pending_transactions_write(object(), "b", operations)  # type: ignore[arg-type]
    states = pending.read_state()

    assert api.get_transaction_by_id.call_count == 5
    listing.assert_not_called()
    assert states["transaction t0"]["amount"] == -11420  # type: ignore[index]


def test_bulk_small_batch_marks_only_failed_item(mocker: MockerFixture) -> None:
    """One unreadable id doesn't lose the others."""
    api = mocker.patch("ynab.TransactionsApi").return_value

    def read(**kwargs: str) -> SimpleNamespace:
        if kwargs["transaction_id"] == "bad":
            raise ynab.ApiException(status=404, reason="Not Found")
        return SimpleNamespace(
            data=SimpleNamespace(transaction=_detail(kwargs["transaction_id"]))
        )

    api.get_transaction_by_id.side_effect = read
    operations: list[dict[str, object]] = [
        {"action": "delete", "id": i} for i in ("good", "bad")
    ]

    states = pending_transactions_write(
        object(),  # type: ignore[arg-type]
        "b",
        operations,
    ).read_state()

    assert states["transaction bad"] is None
    assert states["transaction good"] is not None


def test_bulk_large_batch_uses_one_list_call(mocker: MockerFixture) -> None:
    """Many ids cost one request, against YNAB's hourly rate limit."""
    listing = mocker.patch(
        "ynab_mcp.write_summaries.list_transactions",
        return_value=[_detail(f"t{i}") for i in range(5)],
    )
    api = mocker.patch("ynab.TransactionsApi").return_value
    operations: list[dict[str, object]] = [
        {"action": "delete", "id": f"t{i}"} for i in range(6)
    ]

    states = pending_transactions_write(
        object(),  # type: ignore[arg-type]
        "b",
        operations,
    ).read_state()

    listing.assert_called_once()
    api.get_transaction_by_id.assert_not_called()
    assert states["transaction t5"] is None
    assert states["transaction t0"] is not None


def test_bulk_unhashable_approved_value_still_renders() -> None:
    """A malformed approved value can't crash the prompt."""
    summary = render_bulk(
        _BULK_NAMES,
        [{"action": "create", "account_id": "a1", "approved": ["x"]}],
        {},
    )

    assert "['x']" in summary


def test_scheduled_payee_id_wins_over_payee_name() -> None:
    """YNAB ignores payee_name when payee_id is set, so the prompt must too."""
    fields = {**_SCHEDULED_FIELDS, "payee_id": "p2", "payee_name": "Boyert's"}

    summary = render_scheduled(_NAMES, "create", None, fields, None)

    assert "Payee:      Amazon" in summary
    assert "Boyert's" not in summary


def test_rename_onto_existing_payee_warns_of_merge() -> None:
    """Renaming to an existing payee's name merges them, irreversibly."""
    summary = render_payee_rename(_NAMES, "p1", "amazon")

    assert 'already exists, so YNAB will merge "AMZN Mktp" into it' in summary
    assert "can't be undone" in summary


def test_rename_to_own_name_or_new_name_has_no_merge_warning() -> None:
    """A plain rename says nothing about merging."""
    assert "merge" not in render_payee_rename(_NAMES, "p1", "Brand New")
    assert "merge" not in render_payee_rename(_NAMES, "p1", "AMZN Mktp")


def test_scheduled_update_read_failure_says_unset_fields_clear() -> None:
    """A failed read can't list what clears, so the prompt warns generally."""
    fields = {**_SCHEDULED_FIELDS, "memo": None}

    summary = render_scheduled(_NAMES, "update", "s1", fields, None)

    assert "Any existing value for fields not listed is cleared" in summary


def test_bulk_update_read_failure_mentions_flag_only_if_clearing() -> None:
    """Without current values, only an explicit clear needs a warning."""
    omitted = render_bulk(
        _BULK_NAMES,
        [{"action": "update", "id": "t1", "category_id": "c1"}],
        {"transaction t1": None},
    )
    explicit = render_bulk(
        _BULK_NAMES,
        [{"action": "update", "id": "t1", "flag_color": None}],
        {"transaction t1": None},
    )

    assert "flag" not in omitted.lower()
    assert "Any existing flag is cleared" in explicit


def test_bulk_same_named_categories_show_as_a_change() -> None:
    """A different id is a real change, even when the names match."""
    names = NameDirectory(budget="B", categories={"c1": "Food", "c2": "Food"})
    summary = render_bulk(
        names,
        [{"action": "update", "id": "t1", "category_id": "c1"}],
        {"transaction t1": _txn_state(category_id="c2", category_name="Food")},
    )

    assert "Food  →  Food" in summary
    assert "no change" not in summary


def test_bulk_same_id_is_no_change_when_names_failed() -> None:
    """A failed name lookup doesn't invent a change."""
    names = NameDirectory(budget="B")
    summary = render_bulk(
        names,
        [{"action": "update", "id": "t1", "category_id": "c2"}],
        {"transaction t1": _txn_state()},
    )

    assert "no change" in summary
    assert "→" not in summary


def test_scheduled_same_named_category_change_is_shown() -> None:
    """A different id is a real change, even when the names match."""
    names = NameDirectory(
        budget="B",
        categories={"c9": "Groceries"},
        accounts={"a1": "Chase Checking"},
        payees={"p2": "Netflix"},
    )
    fields = {**_SCHEDULED_FIELDS, "category_id": "c9"}

    summary = render_scheduled(names, "update", "s1", fields, _SCHEDULED_STATE)

    assert "Groceries  →  Groceries" in summary


def test_transaction_state_compares_deleted(mocker: MockerFixture) -> None:
    """A transaction deleted after the prompt must not pass the re-check."""
    api = mocker.patch("ynab.TransactionsApi").return_value
    tombstone = _detail("t1")
    tombstone.deleted = True
    api.get_transaction_by_id.return_value = SimpleNamespace(
        data=SimpleNamespace(transaction=tombstone)
    )
    operations: list[dict[str, object]] = [{"action": "delete", "id": "t1"}]

    states = pending_transactions_write(
        object(),  # type: ignore[arg-type]
        "b",
        operations,
    ).read_state()

    assert states["transaction t1"]["deleted"] is True  # type: ignore[index]


def test_load_names_lets_a_bug_surface(mocker: MockerFixture) -> None:
    """Only YNAB read failures degrade to ids; a programming error propagates."""
    mocker.patch(
        "ynab_mcp.write_summaries.list_budgets", side_effect=AttributeError("bug")
    )

    with pytest.raises(AttributeError):
        load_names(object(), "budget-1")  # type: ignore[arg-type]


def _budget_assign_reads(mocker: MockerFixture, error: Exception) -> object:
    api = mocker.patch("ynab.CategoriesApi").return_value
    api.get_month_category_by_id.side_effect = error
    return pending_budget_assign(
        object(),  # type: ignore[arg-type]
        "b",
        date(2026, 12, 1),
        "c1",
        1000,
    ).read_state


def _scheduled_reads(mocker: MockerFixture, error: Exception) -> object:
    api = mocker.patch("ynab.ScheduledTransactionsApi").return_value
    api.get_scheduled_transaction_by_id.side_effect = error
    return pending_scheduled_write(
        object(),  # type: ignore[arg-type]
        "b",
        "delete",
        "s1",
        {},
    ).read_state


def _bulk_reads(mocker: MockerFixture, error: Exception) -> object:
    api = mocker.patch("ynab.TransactionsApi").return_value
    api.get_transaction_by_id.side_effect = error
    return pending_transactions_write(
        object(),  # type: ignore[arg-type]
        "b",
        [{"action": "delete", "id": "t1"}],
    ).read_state


_READERS = [_budget_assign_reads, _scheduled_reads, _bulk_reads]


@pytest.mark.parametrize("reads", _READERS)
@pytest.mark.parametrize(
    "error",
    [
        ynab.ApiException(status=404, reason="Not Found"),
        urllib3.exceptions.ProtocolError("connection reset"),
    ],
)
def test_ynab_read_failure_marks_item_unavailable(
    mocker: MockerFixture, reads: object, error: Exception
) -> None:
    """A failed YNAB read marks the item unreadable instead of raising."""
    states = reads(mocker, error)()  # type: ignore[operator]

    assert list(states.values()) == [None]


@pytest.mark.parametrize("reads", _READERS)
def test_read_state_lets_a_bug_surface(mocker: MockerFixture, reads: object) -> None:
    """A programming error in a state read propagates, not "unavailable"."""
    with pytest.raises(AttributeError):
        reads(mocker, AttributeError("bug"))()  # type: ignore[operator]


def test_payee_rename_warns_when_merge_check_could_not_run() -> None:
    """Without payee names, the prompt says the irreversible-merge check didn't run."""
    names = NameDirectory(budget="Example Budget")

    text = render_payee_rename(names, "p1", "Amazon")

    assert "Couldn't check" in text
    assert "can't be undone" in text


def test_payee_rename_no_caution_when_names_loaded() -> None:
    """With names loaded and no clash, there's no merge caution."""
    text = render_payee_rename(_NAMES, "p1", "Amazon Prime")

    assert "Couldn't check" not in text
    assert "merge" not in text


def test_unparseable_ynab_response_marks_item_unavailable(
    mocker: MockerFixture,
) -> None:
    """A response the SDK can't parse is a failed read, not a crash."""
    error = pydantic.ValidationError.from_exception_data("Transaction", [])

    states = _bulk_reads(mocker, error)()  # type: ignore[operator]

    assert list(states.values()) == [None]


def test_bulk_reads_the_raw_id_it_writes(mocker: MockerFixture) -> None:
    """The re-check reads the same id the write uses; only the label is cleaned."""
    api = mocker.patch("ynab.TransactionsApi").return_value
    api.get_transaction_by_id.return_value = SimpleNamespace(
        data=SimpleNamespace(transaction=_detail("t1"))
    )

    states = pending_transactions_write(
        object(),  # type: ignore[arg-type]
        "b",
        [{"action": "delete", "id": "t1\n"}],
    ).read_state()

    api.get_transaction_by_id.assert_called_once_with(
        plan_id="b", transaction_id="t1\n"
    )
    assert list(states) == ["transaction t1"]


def test_scheduled_create_reads_nothing(mocker: MockerFixture) -> None:
    """A create never re-checks, even if a stray id was passed."""
    api = mocker.patch("ynab.ScheduledTransactionsApi").return_value

    states = pending_scheduled_write(
        object(),  # type: ignore[arg-type]
        "b",
        "create",
        "s1",
        {},
    ).read_state()

    assert states == {}
    api.get_scheduled_transaction_by_id.assert_not_called()
