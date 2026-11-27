"""Resolve structured care records against the hospital directory."""
from .. import clock, ledger, profile
from . import capacity


def department_id(value):
    matches = [key for key, spec in capacity.DEPARTMENTS.items()
               if spec.get("clinic") and value in (key, spec["name"], *spec.get("aliases", ()))]
    return matches[0] if len(matches) == 1 else None


def doctor_id(value, department=None):
    matches = [key for key, spec in capacity.DOCTORS.items()
               if value in (key, spec["name"]) and (department is None or spec["department"] == department)]
    return matches[0] if len(matches) == 1 else None


def _recorded(patient):
    if not patient:
        return []
    rows = ledger.facts(patient, "x_care_team", until=clock.real.iso(), limit=1)
    return rows[0]["value"] if rows else profile.value(patient, "care_team", [])


def _choice(department, doctor=None):
    spec = capacity.DEPARTMENTS[department]
    result = {"department": spec["name"], "department_id": department, "place": spec["clinic"]["place"]}
    if doctor:
        result.update(doctor=doctor, doctor_name=capacity.DOCTORS[doctor]["name"])
    return result


def select(patient, *, dept=None, doctor=None):
    """Return (department, doctor, choices). Only an explicit selection can override the recorded team."""
    selected_dept = department_id(dept) if dept else None
    selected_doctor = doctor_id(doctor or dept, selected_dept) if doctor or dept else None
    if (doctor and not selected_doctor) or (dept and not (selected_dept or selected_doctor)):
        raise ledger.RuleError("invalid_argument", "医院目录里没有找到这个科室或医生。")
    if selected_doctor:
        if dept and not selected_dept and doctor_id(dept) != selected_doctor:
            raise ledger.RuleError("invalid_argument", "请选择同一门诊的科室和医生。")
        return capacity.doctor_department(selected_doctor), selected_doctor, []

    recorded = []
    for entry in _recorded(patient):
        department = department_id(entry["department"])
        if not department:
            continue
        clinician = doctor_id(entry.get("doctor"), department)
        if not entry.get("doctor") or clinician:
            recorded.append((department, clinician))
    if selected_dept:
        clinicians = {clinician for department, clinician in recorded if department == selected_dept}
        return selected_dept, next(iter(clinicians)) if len(clinicians) == 1 else None, []
    recorded = list(dict.fromkeys(recorded))
    if len(recorded) == 1:
        department, clinician = recorded[0]
        return department, clinician, []
    choices = recorded or [(department, clinician) for department in capacity.DEPARTMENTS
                           for clinician in capacity.clinic_doctors(department)]
    return None, None, [_choice(*entry) for entry in choices]


CHOICE_MESSAGE = "想约哪个科室，或哪位医生的门诊？"
