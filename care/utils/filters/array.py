from django_filters import Filter


class ArrayContainsFilter(Filter):
    """AND filter for Postgres ``ArrayField`` columns.

    ``MultiSelectFilter`` builds ``__in``, which is invalid for an array column.
    This one accepts a comma separated string (``?features=1,5``) and keeps the
    rows whose array contains **every** listed value.
    """

    def filter(self, qs, value):
        if not value:
            return qs
        if not self.field_name:
            return qs
        try:
            values_list = [int(token) for token in value.split(",")]
        except ValueError:
            # Malformed input (non-integer token) is ignored on purpose: the
            # public facility list must never answer 500.
            return qs
        filters = {self.field_name + "__contains": values_list}
        if self.exclude:
            return qs.exclude(**filters)
        return qs.filter(**filters)
