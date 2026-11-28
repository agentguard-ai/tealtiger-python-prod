"""`PolicyTestRunner` must work against a real `TealEngine`.

Every existing test for this class supplies a `MockEngine` that defines `get_policies()`
and `evaluate()`. `TealEngine` has neither. So the suite passed while the class could not
be constructed with the engine it exists to test, and running a suite against a real one
reported **every case as FAILED** with `'TealEngine' object has no attribute 'evaluate'`.

That is a worse failure than a crash: the exception is caught and recorded as a test
failure, so the output looks like a policy denying things it should allow rather than a
harness unable to call its own engine.

It matters because `PolicyTestRunner` is what 1.5.0's release notes and the README tell
callers to use *instead of* the stubbed `PolicyTester`. The documented migration path did
not work.

These tests use the real engine for exactly that reason. A double more capable than the
real class will hide its gaps for as long as nobody tries the real one — which is the
general lesson, not a fact about this class.
"""

import pytest

from tealtiger import PolicyTestRunner, TealEngine
from tealtiger.core.engine import DecisionAction, ModeConfig, PolicyMode, ReasonCode
from tealtiger.core.engine.testing.types import PolicyTestCase

POLICY = {
    "tools": {
        "search": {"allowed": True},
        "file_delete": {"allowed": False},
    }
}


@pytest.fixture
def runner():
    engine = TealEngine(policies=POLICY, mode=ModeConfig(default=PolicyMode.ENFORCE))
    return PolicyTestRunner(engine)


def _case(name, tool, expected):
    return PolicyTestCase(
        name=name,
        context={"agentId": "a", "action": "tool.execute", "tool": tool},
        expected=expected,
    )


class TestItConstructsWithARealEngine:
    def test_construction_does_not_raise(self):
        """Previously AttributeError on `engine.get_policies()`."""
        engine = TealEngine(policies=POLICY)

        assert PolicyTestRunner(engine) is not None

    def test_it_tracks_the_policies_the_engine_holds(self, runner):
        """Coverage reporting needs the policy set, which is why it asks the engine."""
        assert runner.tracked_policies == {"tools.search", "tools.file_delete"}

    def test_an_empty_policy_is_not_a_construction_error(self):
        runner = PolicyTestRunner(TealEngine(policies={}))

        assert runner.tracked_policies == set()


class TestItEvaluatesAgainstTheRealEngine:
    def test_a_correct_expectation_passes(self, runner):
        result = runner.run_test(
            _case(
                "deny is denied",
                "file_delete",
                {
                    "action": DecisionAction.DENY,
                    "reason_codes": [ReasonCode.TOOL_NOT_ALLOWED],
                },
            )
        )

        assert result.passed is True, result.failure_reason

    def test_an_allow_expectation_passes(self, runner):
        result = runner.run_test(
            _case("allow is allowed", "search", {"action": DecisionAction.ALLOW})
        )

        assert result.passed is True, result.failure_reason

    def test_a_wrong_expectation_fails_for_the_right_reason(self, runner):
        """The failure must describe the decision, not the harness.

        This is the assertion that would have caught the original defect: every case
        failed, but with a message about a missing attribute rather than about a verdict.
        """
        result = runner.run_test(
            _case("wrong", "file_delete", {"action": DecisionAction.ALLOW})
        )

        assert result.passed is False
        assert "ALLOW" in result.failure_reason
        assert "DENY" in result.failure_reason
        assert "attribute" not in result.failure_reason

    def test_no_result_fails_because_the_harness_could_not_call_the_engine(self, runner):
        """A guard against the defect returning in any form.

        Whatever a case's verdict is, the reason must never be an AttributeError — that
        is the harness failing, reported as though the policy had an opinion.
        """
        results = [
            runner.run_test(_case("a", "file_delete", {"action": DecisionAction.DENY})),
            runner.run_test(_case("b", "search", {"action": DecisionAction.ALLOW})),
            runner.run_test(_case("c", "unregistered", {"action": DecisionAction.DENY})),
        ]

        for result in results:
            assert "has no attribute" not in (result.failure_reason or "")

    def test_default_deny_reaches_the_runner(self, runner):
        """TA-4 through the harness: an unconfigured tool is denied."""
        result = runner.run_test(
            _case("absent", "unregistered", {"action": DecisionAction.DENY})
        )

        assert result.passed is True, result.failure_reason

    def test_it_records_which_policies_were_exercised(self, runner):
        runner.run_test(_case("deny", "file_delete", {"action": DecisionAction.DENY}))

        assert "tools.file_delete" in runner.tested_policies

    def test_execution_time_is_measured_not_reported_as_zero(self, runner):
        """perf_counter, per the timing fix. A harness reporting 0.0 ms is not timing."""
        result = runner.run_test(
            _case("timed", "file_delete", {"action": DecisionAction.DENY})
        )

        assert result.execution_time > 0


class TestTheEnginePolicyAccessor:
    def test_get_policies_returns_the_configured_document(self):
        engine = TealEngine(policies=POLICY)

        assert engine.get_policies() == POLICY

    def test_it_reflects_what_the_engine_will_enforce(self):
        """Not a snapshot taken at construction; the live document."""
        engine = TealEngine(policies={"tools": {"search": {"allowed": True}}})

        assert engine.get_policies()["tools"]["search"]["allowed"] is True
