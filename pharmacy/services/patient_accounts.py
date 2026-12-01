"""Patient logins managed by pharmacists and technicians.

A cut-down version of user administration (US1.1): holders of
``patients.accounts`` can create, deactivate, reactivate and reset the
password of **patient** accounts only. They cannot see or touch staff
accounts, roles or permissions; every method checks the target is a
patient login.

New and reset accounts get the default password ``Patient<FirstName>``
(first word of the first name) unless the staff member types another, and
must choose their own password at first sign-in.
"""

import re
from typing import Any, Optional

from ..domain.enums import Permission, Role
from ..domain.models import Patient, User
from ..errors import ConflictError, PermissionDeniedError
from .access import _check_password_strength, public_user
from .context import Service

P = Permission


def default_password(first_name: str) -> str:
    """``"Patient"`` + the first word of the first name, e.g. ``PatientMaya``."""
    first_word = (first_name or "").strip().split(" ", 1)[0]
    return f"Patient{first_word}"


class PatientAccountService(Service):
    def __init__(self, ctx, patients):
        super().__init__(ctx)
        self._patients = patients

    # ---- queries ---------------------------------------------------------
    def list_accounts(self, actor: User, query: str = "") -> list[dict[str, Any]]:
        """Patient records with their login (or ``None``), for the
        Patient accounts table."""
        self.access.require(actor, P.PATIENT_ACCOUNTS)
        rows = []
        for patient in self.repos.patients.search(query or ""):
            user = self.repos.users.by_patient(patient.id)
            rows.append({
                "patient": patient,
                "account": public_user(user) if user else None,
                "default_password": default_password(patient.first_name),
            })
        return rows

    # ---- creating accounts -----------------------------------------------
    def create_account(
        self,
        actor: User,
        first_name: str,
        last_name: str,
        date_of_birth: Any,
        phone: Optional[str] = None,
        email: Optional[str] = None,
        address: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
    ) -> dict[str, Any]:
        """Create the patient record and its login together."""
        self.access.require(actor, P.PATIENT_ACCOUNTS)
        patient = self._patients.create_patient(actor, first_name, last_name, date_of_birth, phone, email, address)
        user = self._create_login(actor, patient, username, password)
        return {"patient": patient, "account": public_user(user), "password_was_default": not password}

    def create_account_for_patient(self, actor: User, patient_id: str, username: Optional[str] = None,
                                   password: Optional[str] = None) -> dict[str, Any]:
        """Give an existing patient record a login."""
        self.access.require(actor, P.PATIENT_ACCOUNTS)
        patient = self.repos.patients.get(patient_id)
        if self.repos.users.by_patient(patient.id):
            raise ConflictError(f"{patient.full_name} already has an account")
        user = self._create_login(actor, patient, username, password)
        return {"patient": patient, "account": public_user(user), "password_was_default": not password}

    def _create_login(self, actor: User, patient: Patient, username: Optional[str], password: Optional[str]) -> User:
        username = (username or "").strip() or self._suggest_username(patient)
        return self.access._create_user(
            actor, username, patient.full_name, Role.PATIENT,
            password or default_password(patient.first_name), patient.id, must_change_password=True)

    def _suggest_username(self, patient: Patient) -> str:
        """``first.last`` in lower case (first word of the first name), with
        a number added if taken."""
        first_word = patient.first_name.strip().split(" ", 1)[0]
        base = ".".join(re.sub(r"[^a-z0-9]", "", part.lower()) for part in (first_word, patient.last_name))
        base = base.strip(".") or "patient"
        base = base if len(base) >= 3 else f"{base}.patient"
        candidate, n = base[:36], 2
        while self.repos.users.by_username(candidate):
            candidate, n = f"{base[:34]}{n}", n + 1
        return candidate

    # ---- managing accounts -----------------------------------------------
    def _patient_user(self, actor: User, user_id: str) -> User:
        self.access.require(actor, P.PATIENT_ACCOUNTS)
        user = self.repos.users.find(user_id)
        if user is None or user.role != Role.PATIENT:
            # Do not reveal whether a staff account with that id exists.
            raise PermissionDeniedError("you can only manage patient accounts")
        return user

    def deactivate(self, actor: User, user_id: str) -> User:
        user = self._patient_user(actor, user_id)
        if user.active:
            user.active = False
            self.repos.users.update(user)
            self.audit.record(actor, "USER_DEACTIVATED", "User", user.id, {"username": user.username})
        return user

    def reactivate(self, actor: User, user_id: str) -> User:
        user = self._patient_user(actor, user_id)
        if not user.active:
            user.active = True
            self.repos.users.update(user)
            self.audit.record(actor, "USER_REACTIVATED", "User", user.id, {"username": user.username})
        return user

    def reset_password(self, actor: User, user_id: str, password: Optional[str] = None) -> dict[str, Any]:
        """Reset to the default password (or the one given). The patient
        must choose a new one at next sign-in."""
        user = self._patient_user(actor, user_id)
        patient = self.repos.patients.get(user.patient_id)
        new_password = password or default_password(patient.first_name)
        _check_password_strength(new_password)
        self.access._set_password(actor, user, new_password, must_change=True)
        return {"account": public_user(user), "password_was_default": not password}
