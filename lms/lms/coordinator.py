"""Record-level limits for the Course Coordinator role.

The role's DocPerms open a few doctypes (batches, their students, live classes,
feedback, course progress) so the portal can read and save them directly. The
hooks below narrow that back to the coordinator's own courses and batches,
both for single records (`has_permission`) and for lists (`permission_query_conditions`).
Anyone who already has full access through another role is left alone.
"""

import frappe

from lms.lms.utils import COORDINATOR_ROLE, get_coordinator_batches, get_coordinator_courses

BATCH_ROLES = {"System Manager", "Moderator", "Batch Evaluator"}
COURSE_ROLES = {"System Manager", "Moderator", "Course Creator"}
READ_TYPES = ("read", "select", "print")


def _is_limited(user: str, full_access_roles: set) -> bool:
	if user == "Administrator":
		return False
	roles = set(frappe.get_roles(user))
	return COORDINATOR_ROLE in roles and not roles & full_access_roles


def _in(column: str, values: list) -> str:
	if not values:
		return "1=0"
	return f"{column} in ({', '.join(frappe.db.escape(v) for v in values)})"


# LMS Course: read only, assigned courses
def course_has_permission(doc, ptype="read", user=None, debug=False):
	user = user or frappe.session.user
	if not _is_limited(user, COURSE_ROLES):
		return True
	if ptype not in READ_TYPES:
		return False
	is_instructor = frappe.db.exists(
		"Course Instructor", {"parent": doc.name, "parenttype": "LMS Course", "instructor": user}
	)
	return bool(is_instructor or doc.name in get_coordinator_courses(user))


def course_query(user=None, doctype=None):
	user = user or frappe.session.user
	if not _is_limited(user, COURSE_ROLES):
		return ""
	return _in("`tabLMS Course`.name", get_coordinator_courses(user))


# LMS Course Progress: the coordinator's own progress, or their courses
def course_progress_has_permission(doc, ptype="read", user=None, debug=False):
	user = user or frappe.session.user
	if not _is_limited(user, COURSE_ROLES) or doc.member == user:
		return True
	return ptype in READ_TYPES and doc.course in get_coordinator_courses(user)


def course_progress_query(user=None, doctype=None):
	user = user or frappe.session.user
	if not _is_limited(user, COURSE_ROLES):
		return ""
	return "({} or `tabLMS Course Progress`.member = {})".format(
		_in("`tabLMS Course Progress`.course", get_coordinator_courses(user)), frappe.db.escape(user)
	)


# LMS Batch: listing; writes are checked in LMS Batch's own has_permission
def batch_query(user=None, doctype=None):
	user = user or frappe.session.user
	if not _is_limited(user, BATCH_ROLES):
		return ""
	enrolled = frappe.get_all("LMS Batch Enrollment", {"member": user}, pluck="batch")
	return _in("`tabLMS Batch`.name", get_coordinator_batches(user) + enrolled)


def _member_or_batch_permission(doc, ptype, user, batch_field):
	user = user or frappe.session.user
	if not _is_limited(user, BATCH_ROLES):
		return True
	if doc.get(batch_field) in get_coordinator_batches(user):
		return True
	# Their own records, as a student of some other batch.
	return doc.get("member") == user and ptype in (*READ_TYPES, "create")


def _member_or_batch_query(user, doctype, batch_field):
	user = user or frappe.session.user
	if not _is_limited(user, BATCH_ROLES):
		return ""
	return "({} or `tab{}`.member = {})".format(
		_in(f"`tab{doctype}`.{batch_field}", get_coordinator_batches(user)), doctype, frappe.db.escape(user)
	)


def batch_enrollment_has_permission(doc, ptype="read", user=None, debug=False):
	return _member_or_batch_permission(doc, ptype, user, "batch")


def batch_enrollment_query(user=None, doctype=None):
	return _member_or_batch_query(user, "LMS Batch Enrollment", "batch")


def batch_feedback_has_permission(doc, ptype="read", user=None, debug=False):
	return _member_or_batch_permission(doc, ptype, user, "batch")


def batch_feedback_query(user=None, doctype=None):
	return _member_or_batch_query(user, "LMS Batch Feedback", "batch")


def live_class_query(user=None, doctype=None):
	user = user or frappe.session.user
	if not _is_limited(user, BATCH_ROLES):
		return ""
	enrolled = frappe.get_all("LMS Batch Enrollment", {"member": user}, pluck="batch")
	return _in("`tabLMS Live Class`.batch_name", get_coordinator_batches(user) + enrolled)


def validate_batch_courses(doc, before=None):
	"""A limited coordinator may only add or remove their own courses on a batch."""
	if not _is_limited(frappe.session.user, BATCH_ROLES):
		return
	before = before if before is not None else (doc.get_doc_before_save() if not doc.is_new() else None)
	old = {row.course for row in (before.courses if before else [])}
	new = {row.course for row in doc.courses}
	not_allowed = (old ^ new) - set(get_coordinator_courses())
	if not_allowed:
		titles = [frappe.db.get_value("LMS Course", c, "title") or c for c in sorted(not_allowed)]
		frappe.throw(
			frappe._("You can only add or remove the courses you coordinate: {0}").format(", ".join(titles)),
			frappe.PermissionError,
		)
