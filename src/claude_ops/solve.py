"""solve — hand an optimisation model to the best solver this machine has, and get one plain answer back.

    from ortools.math_opt.python import mathopt
    from claude_ops import solve

    model = mathopt.Model(name="plan")
    x = model.add_integer_variable(lb=0, ub=10, name="x")
    y = model.add_integer_variable(lb=0, ub=10, name="y")
    model.add_linear_constraint(x + 2 * y <= 14)
    model.maximize(3 * x + 2 * y)
    answer = solve.solve(model, time_limit_s=30)
    answer.status, answer.objective, answer.values, answer.solver, answer.seconds

WHY. Planning problems (a schedule, an assignment, a packing, a mix) come up one at a time, and each
time the same questions cost an hour: which solver, how to install it, which modelling language, how
to read its status. This is one function. The model is an OR-Tools MathOpt model, the common form that
every solver below can take. The answer is one small record.

WHICH SOLVER. It tries them in this order and says in the answer which one ran.
  1. Gurobi, only when it solves a model of 2001 variables (see licensed_gurobi). The free
     licence that ships with the gurobipy wheel is limited to 2000 variables and 2000 constraints, and a model that size is
     not real work, so it is never used here.
  2. CP-SAT, when every variable is integer. It is the strongest free solver for scheduling and other
     problems of whole numbers.
  3. HiGHS, for everything else (linear programs and mixed problems with continuous variables).
Gurobi gets the model through its own Python package, gurobipy, and not through MathOpt, so the Gurobi
version does not depend on what OR-Tools can load. That path takes linear constraints and a linear or
quadratic objective. A model with other parts goes on to the next solver.
A solver that refuses the model (CP-SAT needs whole-number coefficients, for one) is skipped and the
next one tries. `allow` limits the choice, for a caller that must not use one of them, and the environment variable
CLAUDE_OPS_SOLVE_ALLOW does the same for a whole process.

WHAT IT NEEDS. Only the Python standard library to import. ortools (which brings CP-SAT and HiGHS) is
imported when `solve` runs, and Gurobi is used only when gurobipy imports and a full licence exists.
`pip install 'claude-ops[solve]'` brings ortools.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path

#: names accepted by `allow` and reported in Answer.solver
GUROBI, CPSAT, HIGHS = "gurobi", "cpsat", "highs"
ORDER = (GUROBI, CPSAT, HIGHS)
#: names the solvers a process may use, separated by commas, for example "cpsat,highs". A licence can
#: forbid some uses (an academic licence forbids commercial work), so the one who starts a process
#: leaves a solver out here and no caller in it can use that solver by accident. Unset means all.
ALLOW_ENV = "CLAUDE_OPS_SOLVE_ALLOW"

#: environment names and files in which Gurobi looks for a licence, in the order it looks
LICENCE_ENV = ("GRB_LICENSE_FILE", "GRB_WLSACCESSID")
LICENCE_FILES = ("~/gurobi.lic", "/opt/gurobi/gurobi.lic", "/Library/gurobi/gurobi.lic")

_licence_cache: dict[str, bool] = {}
_licence_why: dict[str, str] = {}  # why a present licence could not be used

#: parts of a MathOpt model that the gurobipy path does not translate
_UNTRANSLATED = ("quadratic_constraints", "second_order_cone_constraints", "sos1_constraints",
                 "sos2_constraints", "indicator_constraints", "auxiliary_objectives")


@dataclass
class Answer:
    """status is one of optimal, feasible (a solution without proof it is best), infeasible, unbounded,
    infeasible_or_unbounded (the solver proved only that it is one of the two),
    time_limit (no solution found in time), error. values maps each variable's name (_<id> for an unnamed one)
    to its value, and is empty when there is no solution. skipped lists the solvers that were tried and refused, with why."""
    status: str
    objective: float | None
    values: dict[str, float]
    solver: str
    seconds: float
    skipped: list[str] = field(default_factory=list)

    @property
    def has_solution(self) -> bool:
        return self.status in ("optimal", "feasible")


def licence_present(env: dict | None = None) -> bool:
    """True when a Gurobi licence is named by the environment or sits in a usual place. It does not say
    the licence is full; licensed_gurobi asks Gurobi."""
    e = os.environ if env is None else env
    for name in LICENCE_ENV:
        v = e.get(name, "")
        if v and (name != "GRB_LICENSE_FILE" or Path(v).expanduser().is_file()):
            return True
    return any(Path(p).expanduser().is_file() for p in LICENCE_FILES)


def _gurobi(model, time_limit_s: float | None = None, threads: int | None = None):
    """Solve a MathOpt model with gurobipy. Returns (status, objective, {variable id: value}). The
    environment is closed before returning, which gives a floating licence its session back."""
    import gurobipy as gp

    proto = model.export_model()
    unsupported = [name for name in _UNTRANSLATED if len(getattr(proto, name))]
    if unsupported:
        raise ValueError("not translated for gurobipy: " + ", ".join(unsupported))
    inf = float("inf")
    with gp.Env(empty=True) as env:
        env.setParam("OutputFlag", 0)  # before start(), so the licence banner is not printed
        env.start()
        with gp.Model(env=env) as g:
            if time_limit_s is not None:
                g.Params.TimeLimit = time_limit_s
            if threads is not None:
                g.Params.Threads = threads
            v = proto.variables
            x = {i: g.addVar(lb=lo, ub=hi, vtype=gp.GRB.INTEGER if whole else gp.GRB.CONTINUOUS)
                 for i, lo, hi, whole in zip(v.ids, v.lower_bounds, v.upper_bounds, v.integers)}
            rows: dict[int, list] = {}
            mx = proto.linear_constraint_matrix
            for row, col, coef in zip(mx.row_ids, mx.column_ids, mx.coefficients):
                rows.setdefault(row, []).append((coef, x[col]))
            c = proto.linear_constraints
            for i, lo, hi in zip(c.ids, c.lower_bounds, c.upper_bounds):
                terms = rows.get(i, [])
                expr = gp.LinExpr([k for k, _ in terms], [var for _, var in terms])
                if lo == hi:
                    g.addConstr(expr == lo)
                    continue
                if lo > -inf:
                    g.addConstr(expr >= lo)
                if hi < inf:
                    g.addConstr(expr <= hi)
            o = proto.objective
            goal = gp.QuadExpr(o.offset)
            for i, k in zip(o.linear_coefficients.ids, o.linear_coefficients.values):
                goal.add(x[i], k)
            q = o.quadratic_coefficients
            for row, col, k in zip(q.row_ids, q.column_ids, q.coefficients):
                goal.add(x[row] * x[col], k)
            g.setObjective(goal, gp.GRB.MAXIMIZE if o.maximize else gp.GRB.MINIMIZE)
            g.optimize()
            proven = {gp.GRB.INFEASIBLE: "infeasible", gp.GRB.UNBOUNDED: "unbounded",
                      gp.GRB.INF_OR_UNBD: "infeasible_or_unbounded"}
            if g.Status in proven:
                return proven[g.Status], None, {}
            if g.SolCount:
                status = "optimal" if g.Status == gp.GRB.OPTIMAL else "feasible"
                return status, g.ObjVal, {i: var.X for i, var in x.items()}
            return ("time_limit" if g.Status == gp.GRB.TIME_LIMIT else "error"), None, {}


def _why(exc: Exception) -> str:
    return str(exc).splitlines()[0][:160] if str(exc) else type(exc).__name__


def licensed_gurobi() -> bool:
    """True only when Gurobi solves a model larger than the free licence allows (2001 variables). It
    asks through the same function solve() uses, so Gurobi is reported unavailable until that path
    really works. The answer is kept for the life of the process."""
    if "gurobi" in _licence_cache:
        return _licence_cache["gurobi"]
    ok = False
    _licence_why.clear()
    if licence_present():
        try:
            from ortools.math_opt.python import mathopt
            m = mathopt.Model(name="licence_probe")
            for i in range(2001):
                m.add_binary_variable(name=f"b{i}")
            m.minimize(0)
            status = _gurobi(m)[0]
            ok = status == "optimal"
            if not ok:
                _licence_why["gurobi"] = "the licence probe ended " + status
        except Exception as exc:
            _licence_why["gurobi"] = _why(exc)
    _licence_cache["gurobi"] = ok
    return ok


def allowed(allow: tuple[str, ...] = ORDER, env: dict | None = None) -> tuple[str, ...]:
    """`allow` narrowed by the CLAUDE_OPS_SOLVE_ALLOW environment variable. A caller can leave a solver
    out but never put back one the environment left out. A name nobody knows is ignored, so a typo
    leaves fewer solvers and never more."""
    e = os.environ if env is None else env
    raw = e.get(ALLOW_ENV)
    if raw is None:
        return tuple(allow)
    named = {n.strip().lower() for n in raw.split(",") if n.strip()}
    return tuple(s for s in allow if s in named)


def available(allow: tuple[str, ...] = ORDER) -> list[str]:
    """The solvers that can run now, best first, within what the environment allows."""
    allow = allowed(allow)
    out: list[str] = []
    for s in ORDER:
        if s not in allow:
            continue
        if s == GUROBI:
            if licensed_gurobi():
                out.append(s)
        else:
            try:
                import ortools  # noqa: F401
                out.append(s)
            except ImportError:
                pass
    return out


def _all_integer(model) -> bool:
    return all(v.integer for v in model.variables())


def _status(reason) -> str:
    name = getattr(reason, "name", str(reason)).lower()
    return {"optimal": "optimal", "feasible": "feasible", "infeasible": "infeasible",
            "unbounded": "unbounded", "infeasible_or_unbounded": "infeasible_or_unbounded",
            "no_solution_found": "time_limit"}.get(name, "error")


def solve(model, time_limit_s: float | None = None, allow: tuple[str, ...] = ORDER,
          threads: int | None = None) -> Answer:
    """Solve an OR-Tools MathOpt model with the best allowed solver that accepts it. Raises RuntimeError
    when none can run (nothing allowed is installed), and never raises for a model that is infeasible:
    that is a status.

    `threads` is the most threads a solver may use. HiGHS takes its number from the whole process and refuses one
    given for a single solve, so with any number here it runs on one thread, which keeps to the limit."""
    import datetime

    from ortools.math_opt.python import mathopt

    pick = [s for s in available(allow)]
    if CPSAT in pick and not _all_integer(model):
        pick.remove(CPSAT)
    if not pick:
        raise RuntimeError("no solver can run: allowed " + ", ".join(allow) +
                           "; install ortools with: pip install 'claude-ops[solve]'")
    kind = {CPSAT: mathopt.SolverType.CP_SAT, HIGHS: mathopt.SolverType.HIGHS}
    skipped: list[str] = []
    if GUROBI in allowed(allow) and GUROBI not in pick and _licence_why:
        skipped.append("gurobi: " + _licence_why["gurobi"])
    for s in pick:
        t0 = time.monotonic()
        try:
            if s == GUROBI:
                status, objective, by_id = _gurobi(model, time_limit_s, threads)
            else:
                params = mathopt.SolveParameters()
                if time_limit_s is not None:
                    params.time_limit = datetime.timedelta(seconds=time_limit_s)
                if threads is not None and s == HIGHS:
                    params.highs.string_options["parallel"] = "off"
                elif threads is not None:
                    params.threads = threads
                result = mathopt.solve(model, kind[s], params=params)
                status, objective, by_id = _status(result.termination.reason), None, {}
                if status in ("optimal", "feasible"):
                    objective = result.objective_value()
                    by_id = {v.id: x for v, x in result.variable_values().items()}
        except Exception as exc:  # a solver refusing this model, such as CP-SAT with fractional coefficients
            skipped.append(f"{s}: {_why(exc)}")
            continue
        seconds = time.monotonic() - t0
        values = {v.name or f"_{v.id}": by_id[v.id] for v in model.variables() if v.id in by_id}
        return Answer(status, objective, values, s, round(seconds, 4), skipped)
    raise RuntimeError("every solver refused the model: " + "; ".join(skipped))
