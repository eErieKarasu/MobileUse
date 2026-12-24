"""Generic observation-provider registrations, without application imports."""
from __future__ import annotations
from pathlib import Path
from tasks.workflow import ObserverBinding
from tasks.registry import RuntimeRegistry
from perception.observation import ObservationProvider

def register_observers(registry, vision_model=None, *, model_factory=None) -> RuntimeRegistry:
    from perception.pages import PageRecognizer
    from perception.resources import resource_file
    from perception.template_observer import TemplatePageObserver
    from perception.vision_observer import VisionBudget, VisionObservationProvider

    def template_pages(binding: ObserverBinding, root: Path) -> ObservationProvider:
        if binding.resource is None or binding.parameters:
            raise ValueError("Template page provider requires a resource and no extra parameters")
        return TemplatePageObserver(PageRecognizer(resource_file(root, binding.resource)))

    def vision_facts(binding: ObserverBinding, root: Path) -> ObservationProvider:
        from models.remote import RemoteVisionModel
        if binding.resource is not None or vision_model is None:
            raise ValueError("Vision facts require explicit trusted model settings and no resource")
        budget = VisionBudget.model_validate(binding.parameters)
        # No credential lookup or network call during skill validation.
        config = vision_model.model_copy(deep=True)
        identity = config.model_dump_json()
        factory = model_factory or RemoteVisionModel
        return VisionObservationProvider(lambda: factory(config), model_identity=identity, budget=budget)

    def grounded_facts(binding: ObserverBinding, root: Path) -> ObservationProvider:
        from perception.grounding import GroundedObservationProvider, LocalGrounder, ReferenceLocator
        from perception.text import MacVisionTextBackend
        from pydantic import Field
        from core.schemas import StrictModel
        from perception.types import Record
        class Resources(StrictModel):
            ocr_worker: str
            references: str
        class Parameters(Record):
            vision: VisionBudget = Field(default_factory=VisionBudget)
            local_seconds: float = Field(default=10, gt=0, le=30)
        if binding.resource is None:
            raise ValueError("Grounded facts require explicit local resources")
        paths = Resources.model_validate_json(resource_file(root, binding.resource).read_text())
        params = Parameters.model_validate(binding.parameters)
        observer = vision_facts(ObserverBinding(id="vision-facts-v1", parameters=params.vision.model_dump()),root)
        return GroundedObservationProvider(observer,LocalGrounder(
            MacVisionTextBackend(resource_file(root,paths.ocr_worker)),
            ReferenceLocator(resource_file(root,paths.references))),local_seconds=params.local_seconds)

    registry.register_observer("template-pages-v1", template_pages)
    registry.register_observer("vision-facts-v1", vision_facts)
    registry.register_observer("local-grounded-facts-v1", grounded_facts)
    return registry
