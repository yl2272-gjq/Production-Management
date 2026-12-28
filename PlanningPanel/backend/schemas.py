"""
Pydantic schemas for API request/response validation.
"""

from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any


# ── Task ──────────────────────────────────────────────

class TaskOut(BaseModel):
    id: int
    task_no: str
    drawing_no: str
    part_name: str
    quantity: int
    deadline: Optional[str] = None
    frozen: int = 0

    model_config = {"from_attributes": True}


class OperationOut(BaseModel):
    id: int
    source_kind: str
    card_op_id: Optional[str] = None
    plan_item_id: str
    sfc: Optional[str] = None
    material_code: Optional[str] = None
    procedure_code: Optional[str] = None
    hours_source: Optional[str] = None
    task_id: int
    op_no: str
    op_content: Optional[str] = None
    prep_time: float = 0.0
    process_time: float = 0.0
    setup_time: float = 0.0
    extra_time: float = 0.0
    parts_per_fixture: int = 1
    total_time: float = 0.0
    machine_no: Optional[str] = None
    work_type: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    split_group: Optional[int] = None
    sort_order: int = 0
    frozen: int = 0
    # Joined fields
    drawing_no: Optional[str] = None
    part_name: Optional[str] = None
    quantity: Optional[int] = None
    task_no: Optional[str] = None
    deadline: Optional[str] = None

    model_config = {"from_attributes": True}


class TaskWithOps(TaskOut):
    operations: List[OperationOut] = []


class ImportResult(BaseModel):
    tasks_imported: int
    operations_created: int
    errors: List[str] = []


class BatchHoursIn(BaseModel):
    hours: Dict[str, Any]
    work_type: str
    source: str
    save_to_ledger: bool = False


class PlanHoursIn(BaseModel):
    hours: Dict[str, Any]
    preview: bool = False
    override_conflicts: bool = False


class PlanStateIn(BaseModel):
    action: str


class PlanSplitIn(BaseModel):
    quantities: List[str]


class PlanMergeIn(BaseModel):
    plan_item_ids: List[str]


# ── Work Hours ────────────────────────────────────────

class WorkHourIn(BaseModel):
    product_no: Optional[str] = None
    part_no: str
    part_name: Optional[str] = None
    op_no: str
    op_content: Optional[str] = None
    prep_time: float = 0.0
    process_time: float = 0.0
    setup_time: float = 0.0
    parts_per_fixture: int = 1
    work_type: Optional[str] = 'CNC'


class WorkHourUpdate(BaseModel):
    product_no: Optional[str] = None
    part_no: Optional[str] = None
    part_name: Optional[str] = None
    op_no: Optional[str] = None
    op_content: Optional[str] = None
    prep_time: Optional[float] = None
    process_time: Optional[float] = None
    setup_time: Optional[float] = None
    parts_per_fixture: Optional[int] = None
    work_type: Optional[str] = None


class WorkHourOut(BaseModel):
    id: int
    product_no: Optional[str] = None
    part_no: str
    part_name: Optional[str] = None
    op_no: str
    op_content: Optional[str] = None
    prep_time: float = 0.0
    process_time: float = 0.0
    setup_time: float = 0.0
    parts_per_fixture: int = 1
    work_type: Optional[str] = None

    model_config = {"from_attributes": True}


class WorkHourPage(BaseModel):
    items: List[WorkHourOut]
    total: int
    page: int
    page_size: int


# ── Machines ───────────────────────────────────────────

class MachineOut(BaseModel):
    machine_no: str
    machine_type: str
    display_order: int = 0

    model_config = {"from_attributes": True}


# ── Delete ────────────────────────────────────────────

class DeleteResult(BaseModel):
    ok: bool
    deleted: str  # "operation" | "part" | "task"
    count: int
    message: str


# ── CNC Assignment ────────────────────────────────────

class AssignIn(BaseModel):
    machine_no: str
    start_time: Optional[str] = None


class BatchAssignIn(BaseModel):
    op_ids: List[int]
    machine_no: str


class SplitIn(BaseModel):
    num_parts: int = Field(ge=2, le=50, description="Number of parts to split into")


class FreezeIn(BaseModel):
    frozen: int = Field(ge=0, le=1, description="1=frozen, 0=unfrozen")


class BatchFreezeIn(BaseModel):
    op_ids: List[int]
    frozen: int = Field(ge=0, le=1)


class ClearTimeIn(BaseModel):
    op_ids: List[int]


class BatchDeleteTasksIn(BaseModel):
    task_ids: List[int]


class ExtraTimeIn(BaseModel):
    extra_minutes: int = Field(ge=0, le=10000, description="Additional minutes to add to operation")
    preview: bool = False
    override_conflicts: bool = False


# ── Deadline ───────────────────────────────────────────

class BatchDeadlineIn(BaseModel):
    task_ids: List[int]
    deadline: Optional[str] = None  # "YYYY-MM-DD" or None to clear


class DeadlineResult(BaseModel):
    ok: bool
    updated_tasks: int
    deadline: Optional[str]
    message: str


# ── Rest Days ──────────────────────────────────────────

class RestDayIn(BaseModel):
    date: str
    label: str = ""


class RestDayOut(BaseModel):
    date: str
    label: str = ""

    model_config = {"from_attributes": True}


class RestDaysListOut(BaseModel):
    rest_days: List[RestDayOut]
