"""User-visible failure details from recipe protocol messages."""

from frago.recipes.exceptions import RecipeExecutionError
from frago.recipes.runner import RecipeRunner
from frago.recipes.runtime.frago_recipe import MSG_PROGRESS, MSG_RESULT, _emit


def test_crash_after_progress_keeps_the_redacted_cause(capsys):
    _emit(MSG_PROGRESS, recipe="demo", note="发送通知", step=1, of=1)
    stdout = capsys.readouterr().out
    stderr = (
        "Traceback (most recent call last):\n"
        "RuntimeError: network EOF; api_key=fixture-only-value\n"
    )
    error = RecipeExecutionError(
        "demo", "python", 1, stdout=stdout, stderr=stderr,
        detail=RecipeRunner._recipe_failure_reason(stdout, stderr),
    )

    assert "发送通知" in str(error)
    assert "RuntimeError: network EOF" in str(error)
    assert "Traceback" not in str(error)
    assert "fixture-only-value" not in str(error)


def test_progress_without_stderr_keeps_the_progress_hint(capsys):
    _emit(MSG_PROGRESS, recipe="demo", note="发送通知", step=1, of=1)
    assert "就没下文了" in RecipeRunner._recipe_failure_reason(capsys.readouterr().out, " \n")


def test_structured_failure_still_takes_precedence(capsys):
    _emit(MSG_PROGRESS, recipe="demo", note="发送通知", step=1, of=1)
    _emit(MSG_RESULT, recipe="demo", error={"message": "Missing recipient"})
    assert RecipeRunner._recipe_failure_reason(
        capsys.readouterr().out, "RuntimeError: diagnostic noise"
    ) == "Missing recipient"
