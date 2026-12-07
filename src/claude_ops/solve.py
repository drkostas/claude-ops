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
every solver below reads. The answer is one small record.

WHICH SOLVER. It tries them in this order and says in the answer which one ran.
  1. Gurobi, only when MathOpt can run it on a model of 2001 variables (see licensed_gurobi). The free
     licence that ships with the gurobipy wheel is limited to 2000 variables and 2000 constraints, and a model that size is
     not real work, so it is never used here.
  2. CP-SAT, when every variable is integer. It is the strongest free solver for scheduling and other
     problems of whole numbers.
  3. HiGHS, for everything else (linear programs and mixed problems with continuous variables).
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


@dataclass
class Answer:
    """status is one of optimal, feasible (a solution without proof it is best), infeasible, unbounded,
    infeasible_or_unbounded (the solver proved only that it is one of the two),
    time_limit (no solution found in time), error. values maps each variable's name to its value, and is
    empty when there is no solution. skipped lists the solvers that were tried and refused, with why."""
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


def licensed_gurobi() -> bool:
    """True only when MathOpt can run Gurobi on a model larger than the free licence allows (2001
    variables). It asks through the same path solve() uses (mathopt.SolverType.GUROBI), so Gurobi is
    reported unavailable until that path really works, whatever gurobipy alone can do. The answer is
    kept for the life of the process."""
    if "gurobi" in _licence_cache:
        return _licence_cache["gurobi"]
    ok = False
    if licence_present():
        try:
            from ortools.math_opt.python import mathopt
            m = mathopt.Model(name="licence_probe")
            for i in range(2001):
                m.add_binary_variable(name=f"b{i}")
            m.minimize(0)
            r = mathopt.solve(m, mathopt.SolverType.GUROBI)
            ok = r.termination.reason == mathopt.TerminationReason.OPTIMAL
        except Exception:
            ok = False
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
    that is a status."""
    import datetime

    from ortools.math_opt.python import mathopt

    pick = [s for s in available(allow)]
    if CPSAT in pick and not _all_integer(model):
        pick.remove(CPSAT)
    if not pick:
        raise RuntimeError("no solver can run: allowed " + ", ".join(allow) +
                           "; install ortools with: pip install 'claude-ops[solve]'")
    kind = {GUROBI: mathopt.SolverType.GUROBI, CPSAT: mathopt.SolverType.CP_SAT,
            HIGHS: mathopt.SolverType.HIGHS}
    skipped: list[str] = []
    for s in pick:
        params = mathopt.SolveParameters()
        if time_limit_s is not None:
            params.time_limit = datetime.timedelta(seconds=time_limit_s)
        if threads is not None:
            params.threads = threads
        t0 = time.monotonic()
        try:
            result = mathopt.solve(model, kind[s], params=params)
        except Exception as exc:  # a solver refusing this model, such as CP-SAT with fractional coefficients
            skipped.append(f"{s}: {str(exc).splitlines()[0][:160] if str(exc) else type(exc).__name__}")
            continue
        seconds = time.monotonic() - t0
        status = _status(result.termination.reason)
        values: dict[str, float] = {}
        objective = None
        if status in ("optimal", "feasible"):
            objective = result.objective_value()
            values = {v.name: x for v, x in result.variable_values().items()}
        return Answer(status, objective, values, s, round(seconds, 4), skipped)
    raise RuntimeError("every solver refused the model: " + "; ".join(skipped))
