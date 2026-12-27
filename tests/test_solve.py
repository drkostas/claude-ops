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


def test_a_thread_limit_reaches_each_solver_in_the_form_it_takes(monkeypatch):
    """HiGHS refuses a thread count for one solve, so it is told to run on one thread. CP-SAT gets the number."""
    from ortools.math_opt.python import mathopt
    m = mathopt.Model()
    x = m.add_variable(lb=0, ub=3.5, name="x")
    m.maximize(x)
    seen, real = [], mathopt.solve
    monkeypatch.setattr(mathopt, "solve", lambda model, kind, params: seen.append(params) or real(model, kind, params=params))
    a = solve.solve(m, allow=("highs",), threads=4)
    assert (a.solver, a.objective, a.skipped) == ("highs", pytest.approx(3.5), [])
    assert (seen[0].threads, seen[0].highs.string_options["parallel"]) == (None, "off")
    assert solve.solve(knapsack(), allow=("cpsat",), threads=2).status == "optimal" and seen[1].threads == 2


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
    # The probe uses the function solve() uses, so a Gurobi that cannot run is never offered, and the
    # answer says why a licence that is present was not used.
    def refuse(*a, **k):
        raise RuntimeError("no session free")
    monkeypatch.setattr(solve, "_gurobi", refuse)
    monkeypatch.setattr(solve, "licence_present", lambda env=None: True)
    monkeypatch.delenv(solve.ALLOW_ENV, raising=False)
    solve._licence_cache.clear()
    try:
        a = solve.solve(knapsack())
        assert a.solver == "cpsat" and a.skipped == ["gurobi: no session free"]
        assert solve.solve(knapsack(), allow=("cpsat",)).skipped == []
    finally:
        solve._licence_cache.clear()
        solve._licence_why.clear()


def test_unnamed_variables_keep_their_own_values():
    m = mathopt.Model()
    x, y = m.add_integer_variable(lb=0, ub=2), m.add_integer_variable(lb=0, ub=5)
    m.maximize(x + y)
    assert sorted(solve.solve(m, allow=("cpsat",)).values.values()) == [2.0, 5.0]


# The translation for gurobipy, on models small enough for any licence the package comes with.
# Those licences expire, and an old Python gets an old package, so a test that needs Gurobi to run is
# skipped, saying why, when it cannot start.

@pytest.fixture
def gurobi_runs():
    gp = pytest.importorskip("gurobipy")
    try:
        with gp.Env(empty=True) as env:
            env.setParam("OutputFlag", 0)
            env.start()
    except gp.GurobiError as exc:
        pytest.skip(f"gurobipy cannot start here: {exc}")

def mixed():
    m = mathopt.Model()
    x = m.add_integer_variable(lb=0, ub=10, name="x")
    y = m.add_variable(lb=-5, name="y")
    z = m.add_variable(lb=0, ub=10, name="z")
    m.add_linear_constraint(lb=2, ub=8, expr=x + y)
    m.add_linear_constraint(x - z == 1)
    m.add_linear_constraint(y >= -3)
    m.minimize(2 * y - 3 * x + z + 7)
    return m


def test_gurobi_translation_agrees_with_highs(gurobi_runs):
    want = solve.solve(mixed(), allow=("highs",))
    status, objective, by_id = solve._gurobi(mixed())
    assert (status, want.status) == ("optimal", "optimal")
    assert objective == pytest.approx(want.objective)
    assert [by_id[i] for i in range(3)] == pytest.approx([want.values[n] for n in "xyz"])


def test_gurobi_translation_infeasible_and_quadratic(gurobi_runs):
    m = mathopt.Model()
    x = m.add_integer_variable(lb=0, ub=3)
    m.add_linear_constraint(x >= 5)
    m.maximize(x)
    assert solve._gurobi(m) == ("infeasible", None, {})
    q = mathopt.Model()
    y = q.add_variable(lb=-10, ub=10)
    q.minimize(y * y - 4 * y)
    status, objective, by_id = solve._gurobi(q)
    assert status == "optimal" and objective == pytest.approx(-4) and by_id[0] == pytest.approx(2)


def test_gurobi_translation_refuses_what_it_does_not_translate():
    pytest.importorskip("gurobipy")
    m = mathopt.Model()
    x, b = m.add_variable(lb=0, ub=5), m.add_binary_variable()
    m.add_indicator_constraint(indicator=b, implied_constraint=x <= 1)
    m.maximize(x)
    with pytest.raises(ValueError, match="indicator_constraints"):
        solve._gurobi(m)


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
