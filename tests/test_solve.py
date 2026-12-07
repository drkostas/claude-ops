"""solve: the choice of solver, the plain answer, a refused model, and the free Gurobi licence never used."""
import pytest

pytest.importorskip("ortools")
from ortools.math_opt.python import mathopt  # noqa: E402

from claude_ops import solve  # noqa: E402


def knapsack():
    m = mathopt.Model(name="k")
    x = m.add_integer_variable(lb=0, ub=10, name="x")
    y = m.add_integer_variable(lb=0, ub=10, name="y")
    m.add_linear_constraint(x + 2 * y <= 14)
    m.maximize(3 * x + 2 * y)
    return m


def test_whole_number_model_goes_to_cpsat_and_is_optimal():
    a = solve.solve(knapsack(), time_limit_s=20, allow=("cpsat", "highs"))
    assert (a.status, a.solver, a.objective) == ("optimal", "cpsat", 34.0)
    assert a.values == {"x": 10.0, "y": 2.0}
    assert a.has_solution


def test_continuous_variable_goes_to_highs():
    m = mathopt.Model()
    x = m.add_variable(lb=0, ub=4, name="x")
    m.add_linear_constraint(2 * x <= 7)
    m.maximize(x)
    a = solve.solve(m, allow=("cpsat", "highs"))
    assert (a.solver, a.status) == ("highs", "optimal")
    assert a.objective == pytest.approx(3.5)


def test_fractional_coefficients_fall_back_when_cpsat_refuses():
    m = mathopt.Model()
    x = m.add_integer_variable(lb=0, ub=10, name="x")
    m.add_linear_constraint(0.5 * x <= 2.25)
    m.maximize(x)
    a = solve.solve(m, allow=("cpsat", "highs"))
    assert a.status == "optimal" and a.objective == pytest.approx(4.0)


def test_infeasible_is_a_status_and_not_an_error():
    m = mathopt.Model()
    x = m.add_integer_variable(lb=0, ub=3, name="x")
    m.add_linear_constraint(x >= 5)
    m.maximize(x)
    a = solve.solve(m, allow=("cpsat", "highs"))
    assert a.status == "infeasible" and a.values == {} and not a.has_solution


def test_no_allowed_solver_says_what_to_install():
    with pytest.raises(RuntimeError, match="no solver can run"):
        solve.solve(knapsack(), allow=())


def test_gurobi_is_never_chosen_without_a_full_licence(monkeypatch):
    monkeypatch.setattr(solve, "licensed_gurobi", lambda: False)
    assert solve.GUROBI not in solve.available()
    assert solve.solve(knapsack()).solver != "gurobi"


def test_gurobi_is_first_when_licensed(monkeypatch):
    monkeypatch.setattr(solve, "licensed_gurobi", lambda: True)
    assert solve.available()[0] == "gurobi"


def test_licence_present_reads_the_environment_and_named_file(tmp_path, monkeypatch):
    monkeypatch.setattr(solve, "LICENCE_FILES", ())
    assert not solve.licence_present({})
    assert not solve.licence_present({"GRB_LICENSE_FILE": str(tmp_path / "none.lic")})
    f = tmp_path / "gurobi.lic"
    f.write_text("x")
    assert solve.licence_present({"GRB_LICENSE_FILE": str(f)})
    assert solve.licence_present({"GRB_WLSACCESSID": "abc"})


def test_free_gurobi_licence_is_refused_when_no_licence_file(monkeypatch):
    monkeypatch.setattr(solve, "LICENCE_FILES", ())
    for k in solve.LICENCE_ENV:
        monkeypatch.delenv(k, raising=False)
    solve._licence_cache.clear()
    assert solve.licensed_gurobi() is False
    solve._licence_cache.clear()


def test_probe_and_solve_agree_on_gurobi(monkeypatch):
    # The probe must use the path solve() uses, so a Gurobi that MathOpt cannot run is never offered.
    from ortools.math_opt.python import mathopt
    monkeypatch.setattr(solve, "licence_present", lambda env=None: True)
    solve._licence_cache.clear()
    try:
        offered = solve.licensed_gurobi()
        try:
            r = mathopt.solve(knapsack(), mathopt.SolverType.GUROBI)
            runs = r.termination.reason == mathopt.TerminationReason.OPTIMAL
        except Exception:
            runs = False
        if offered:
            assert runs
        a = solve.solve(knapsack(), allow=("gurobi", "cpsat", "highs"))
        assert a.status == "optimal" and (a.solver == "gurobi") == offered
        if not offered:
            assert a.solver != "gurobi"
    finally:
        solve._licence_cache.clear()


def test_probe_fails_when_mathopt_cannot_run_gurobi(monkeypatch):
    from ortools.math_opt.python import mathopt

    def refuse(*a, **k):
        raise RuntimeError("std::exception")
    monkeypatch.setattr(mathopt, "solve", refuse)
    monkeypatch.setattr(solve, "licence_present", lambda env=None: True)
    solve._licence_cache.clear()
    try:
        assert solve.licensed_gurobi() is False
    finally:
        solve._licence_cache.clear()


def test_infeasible_or_unbounded_is_its_own_status():
    from ortools.math_opt.python import mathopt
    assert solve._status(mathopt.TerminationReason.INFEASIBLE_OR_UNBOUNDED) == "infeasible_or_unbounded"
    assert solve._status(mathopt.TerminationReason.INFEASIBLE) == "infeasible"


def test_environment_narrows_the_solvers_and_a_caller_cannot_widen_it(monkeypatch):
    monkeypatch.setenv(solve.ALLOW_ENV, "cpsat, highs")
    assert solve.allowed() == ("cpsat", "highs")
    assert solve.allowed(("gurobi", "cpsat")) == ("cpsat",)
    monkeypatch.setattr(solve, "licensed_gurobi", lambda: True)
    assert solve.GUROBI not in solve.available(("gurobi", "cpsat", "highs"))
    monkeypatch.setenv(solve.ALLOW_ENV, "")
    assert solve.allowed() == ()
    with pytest.raises(RuntimeError, match="no solver can run"):
        solve.solve(knapsack())


def test_environment_unset_allows_everything_and_a_typo_leaves_fewer(monkeypatch):
    monkeypatch.delenv(solve.ALLOW_ENV, raising=False)
    assert solve.allowed() == solve.ORDER
    monkeypatch.setenv(solve.ALLOW_ENV, "cpsatt,highs")
    assert solve.allowed() == ("highs",)
