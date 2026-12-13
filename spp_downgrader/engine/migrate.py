"""Takes one object stream through every step of a conversion."""
from collections import Counter

from . import hbo, rules


class Migration:
    """The converted objects, and a count of what the target has no place for."""

    def __init__(self, dataset, data, profile, *, unreadable_graphs=(), captures=None):
        self.dataset, self.profile = dataset, profile
        self.lost_items, self.lost_fields, self.unknown_types = Counter(), Counter(), Counter()
        self.root, registry, version = hbo.read(data)
        self.version = profile.data_version(dataset, version)
        if captures:
            captures.apply(self.root, dataset)
        for step in profile.steps:
            if step.registry and not registry:
                raise ValueError(f"Unsupported HBO migration: inline framing cannot become Painter {step.target}")
            registry, unknown = step.registry, Counter()
            rules.convert(self.root, step, self.lost_items)
            rules.prune(self.root, step, unreadable_graphs)
            rules.project(self.root, step, self.lost_fields, unknown)
            self.unknown_types |= unknown

    def write(self):
        return hbo.write(self.root, self.profile.registry, self.version)

    @property
    def losses(self):
        return [f"{self.dataset}: {field} keeps its first object and discards {count} additional object(s)."
                for field, count in sorted(self.lost_items.items())] + [
            f"{self.dataset}: {field} is absent from the target schema; discards {count} source field instance(s)."
            for field, count in sorted(self.lost_fields.items())]

    @property
    def doubts(self):
        """Object types that are copied as they are, because the target's schema does not have them."""
        return [f"{self.dataset}: {name} is an unrecognised object type; "
                f"the target may not understand its {count} instance(s)."
                for name, count in sorted(self.unknown_types.items())]
