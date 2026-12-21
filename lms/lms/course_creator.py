"""Record-level limits for the Course Creator role.

The role's DocPerms let it write courses, sessions, modules and lessons so the
portal can save them directly. The hooks below narrow every change back to the
courses the user may edit (`can_modify_course`): the ones they created, were
assigned in LMS Course Creator, or teach. Reading stays open, as before.
Anyone who already has full access through another role is left alone.
"""

import frappe

from lms.lms.utils import can_modify_course

CREATOR_ROLE = "Course Creator"
FULL_ACCESS_ROLES = {"System Manager", "Moderator"}
READ_TYPES = ("read", "select", "print", "email", "export", "report")


def _is_limited(user: str) -> bool:
	if user == "Administrator":
		return False
	roles = set(frappe.get_roles(user))
	return CREATOR_ROLE in roles and not roles & FULL_ACCESS_ROLES


def course_has_permission(doc, ptype="read", user=None, debug=False):
	user = user or frappe.session.user
	if not _is_limited(user) or ptype in READ_TYPES:
		return True
	# Creating a new course is the point of the role.
	if ptype == "create" and doc.is_new():
		return True
	return can_modify_course(doc.name, user)


def course_content_has_permission(doc, ptype="read", user=None, debug=False):
	"""Course Chapter, Course Module and Course Lesson follow their course."""
	user = user or frappe.session.user
	if not _is_limited(user) or ptype in READ_TYPES:
		return True
	return can_modify_course(doc.get("course"), user)
