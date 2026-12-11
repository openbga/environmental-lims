"""SQL building blocks that keep a query's cost independent of the planner's statistics."""

from django.db.models import BooleanField, F, Func, Subquery
from django.db.models.expressions import Expression


class InSet(Func):
    """`column IN (one-column queryset)`, evaluated as `column = ANY (ARRAY(subquery))`.

    The subquery runs once, as an initial plan, and the column is compared with the resulting
    array. A plain `IN (SELECT ...)` placed in a CASE, an aggregate FILTER or one arm of an OR is
    a per-row subplan, and PostgreSQL runs it hashed only when its estimate says it is small; on a
    database without statistics (just restored, imported or reset) it can run it again for every
    row. Use this for such places. A top-level `pk__in=` filter is fine as it is.
    """

    output_field = BooleanField()
    arity = 2

    def __init__(self, column, queryset):
        column = column if isinstance(column, Expression) else F(column)
        super().__init__(column, Subquery(queryset))

    def as_sql(self, compiler, connection, **extra):
        (column, column_params), (subquery, subquery_params) = (
            compiler.compile(expression) for expression in self.source_expressions
        )
        return f"({column} = ANY (ARRAY{subquery}))", [*column_params, *subquery_params]
