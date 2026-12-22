"""API methods for the LMS."""

import json
import os
import re
import shutil
import xml.etree.ElementTree as ET
import zipfile
from datetime import timedelta
from xml.dom.minidom import parseString

import frappe
from frappe import _
from frappe.desk.doctype.notification_log.notification_log import make_notification_logs
from frappe.integrations.frappe_providers.frappecloud_billing import (
	current_site_info,
	is_fc_site,
)
from frappe.translate import get_all_translations
from frappe.utils import (
	add_days,
	cint,
	strip_html_tags,
	date_diff,
	flt,
	format_date,
	format_datetime,
	get_datetime,
	getdate,
	now,
)
from frappe.utils.response import Response
from pypika import functions as fn

from lms.lms.course_import_export import export_course_zip, import_course_zip
from lms.lms.doctype.course_lesson.course_lesson import save_progress
from lms.lms.utils import (
	COORDINATOR_ROLE,
	LMS_ROLES,
	can_lock_course,
	can_manage_batch,
	can_modify_batch,
	can_modify_course,
	ensure_course_unlocked,
	can_view_course,
	get_batch_details,
	get_course_details,
	get_evaluator,
	get_field_meta,
	get_instructors,
	get_lms_route,
	get_coordinator_batches,
	get_coordinator_courses,
	has_coordinator_role,
	has_course_instructor_role,
	has_evaluator_role,
	has_lms_role,
	has_moderator_role,
	is_scoped_coordinator,
	parse_chapter_instructors,
)


@frappe.whitelist()
def get_user_info():
	if frappe.session.user == "Guest":
		return None

	user = frappe.db.get_value(
		"User",
		frappe.session.user,
		["name", "email", "enabled", "user_image", "full_name", "user_type", "username", "bio", "headline"],
		as_dict=1,
	)
	user["roles"] = frappe.get_roles(user.name)
	user.is_instructor = "Course Creator" in user.roles
	user.is_moderator = "Moderator" in user.roles
	user.is_evaluator = "Batch Evaluator" in user.roles
	user.is_coordinator = COORDINATOR_ROLE in user.roles
	user.is_student = not (
		user.is_instructor or user.is_moderator or user.is_evaluator or user.is_coordinator
	)
	user.is_fc_site = is_fc_site()
	user.is_system_manager = "System Manager" in user.roles
	user.sitename = frappe.local.site
	user.developer_mode = frappe.conf.developer_mode
	if user.is_fc_site and user.is_system_manager:
		user.site_info = current_site_info()
	return user


@frappe.whitelist(allow_guest=True)
def get_translations():
	if frappe.session.user != "Guest":
		language = frappe.db.get_value("User", frappe.session.user, "language")
	else:
		language = frappe.db.get_single_value("System Settings", "language")
	return get_all_translations(language)


@frappe.whitelist()
def validate_billing_access(billing_type: str, name: str):
	doctype = "LMS Batch" if billing_type == "batch" else "LMS Course"
	access, message = verify_billing_access(doctype, name, billing_type)

	address = frappe.db.get_value(
		"Address",
		{"email_id": frappe.session.user},
		[
			"name",
			"address_title as billing_name",
			"address_line1",
			"address_line2",
			"city",
			"state",
			"country",
			"pincode",
			"phone",
		],
		as_dict=1,
	)

	payment_fields = get_payment_field_meta()
	address_fields = get_field_meta(
		"Address",
		[
			"address_line1",
			"address_line2",
			"city",
			"state",
			"country",
			"pincode",
			"phone",
		],
	)
	billing_field_meta = {**payment_fields, **address_fields}

	return {
		"access": access,
		"message": message,
		"address": address,
		"billing_field_meta": billing_field_meta,
	}


@frappe.whitelist()
def get_payment_field_meta():
	return get_field_meta(
		"LMS Payment",
		[
			"member",
			"billing_name",
			"source",
			"payment_for_document_type",
			"payment_for_document",
			"currency",
			"amount",
			"amount_with_gst",
			"original_amount",
			"discount_amount",
			"coupon",
			"coupon_code",
			"address",
			"gstin",
			"pan",
			"payment_id",
			"order_id",
			"member_consent",
		],
	)


def verify_billing_access(doctype, name, billing_type):
	access = True
	message = ""

	if frappe.session.user == "Guest":
		access = False
		message = _("Please login to continue with payment.")

	if access and billing_type not in ["course", "batch", "certificate"]:
		access = False
		message = _("Module is incorrect.")

	if access and not frappe.db.exists(doctype, name):
		access = False
		message = _("Module Name is incorrect or does not exist.")

	if access and billing_type == "course":
		membership = frappe.db.exists("LMS Enrollment", {"member": frappe.session.user, "course": name})
		if membership:
			access = False
			message = _("You are already enrolled for this course.")

	elif access and billing_type == "batch":
		membership = frappe.db.exists("LMS Batch Enrollment", {"member": frappe.session.user, "batch": name})
		if membership:
			access = False
			message = _("You are already enrolled for this batch.")

		seat_count = frappe.get_cached_value("LMS Batch", name, "seat_count")
		number_of_students = frappe.db.count("LMS Batch Enrollment", {"batch": name})
		if seat_count <= number_of_students:
			access = False
			message = _("Batch is sold out.")

		start_date = frappe.get_cached_value("LMS Batch", name, "start_date")
		if start_date and date_diff(start_date, now()) < 0:
			access = False
			message = _("Batch has already started.")

	elif access and billing_type == "certificate":
		purchased_certificate = frappe.db.exists(
			"LMS Enrollment",
			{
				"course": name,
				"member": frappe.session.user,
				"purchased_certificate": 1,
			},
		)
		if purchased_certificate:
			access = False
			message = _("You have already purchased the certificate for this course.")

	return access, message


@frappe.whitelist(allow_guest=True)
def get_job_details(job: str):
	return frappe.db.get_value(
		"Job Opportunity",
		job,
		[
			"job_title",
			"location",
			"country",
			"type",
			"work_mode",
			"company_name",
			"company_logo",
			"company_website",
			"name",
			"creation",
			"description",
			"owner",
		],
		as_dict=1,
	)


@frappe.whitelist()
def get_application_users(user_names: list | str):
	# temp function workaround:reverting once upstream restores dotted-field JOINs in `frappe.client.get_list`
	if isinstance(user_names, str):
		user_names = json.loads(user_names)
	if not user_names:
		return []

	visible = frappe.get_list(
		"LMS Job Application",
		filters={"user": ["in", user_names]},
		fields=["user"],
		pluck="user",
	)
	visible_user_names = list(set(visible))
	if not visible_user_names:
		return []

	return frappe.get_all(
		"User",
		filters={"name": ["in", visible_user_names]},
		fields=["name", "user_image", "full_name", "email"],
	)


def sanitize_job_filters(filters, or_filters):
	ALLOWED_FILTERS = ("status", "type", "work_mode", "country")
	ALLOWED_OR_FILTERS = ("job_title", "company_name", "location")

	filters = {f: v for f, v in (filters or {}).items() if f in ALLOWED_FILTERS}
	or_filters = {f: v for f, v in (or_filters or {}).items() if f in ALLOWED_OR_FILTERS}

	if filters.get("status") == "Closed" and "Moderator" not in frappe.get_roles():
		filters["owner"] = frappe.session.user

	return filters, or_filters


@frappe.whitelist(allow_guest=True)
def get_job_opportunities(
	filters: dict = None,
	or_filters: dict = None,
	start: int = 0,
	page_length: int = 40,
	limit_start: int = None,
	limit_page_length: int = None,
):
	if limit_page_length is not None:
		page_length = cint(limit_page_length)
	if limit_start is not None:
		start = cint(limit_start)
	filters, or_filters = sanitize_job_filters(filters, or_filters)

	jobs = frappe.get_all(
		"Job Opportunity",
		filters=filters,
		or_filters=or_filters,
		fields=[
			"job_title",
			"location",
			"country",
			"type",
			"work_mode",
			"company_name",
			"company_logo",
			"name",
			"creation",
			"description",
		],
		start=start,
		page_length=page_length,
		order_by="creation desc",
	)

	for job in jobs:
		job.description = frappe.utils.strip_html_tags(job.description)
		job.applicants = frappe.db.count("LMS Job Application", {"job": job.name})
	return jobs


@frappe.whitelist(allow_guest=True)
def get_job_opportunities_count(filters: dict = None, or_filters: dict = None):
	filters, or_filters = sanitize_job_filters(filters, or_filters)
	return frappe.db.count("Job Opportunity", filters, or_filters)


@frappe.whitelist(allow_guest=True)
def get_chart_details():
	details = frappe._dict()
	details.enrollments = frappe.db.count("LMS Enrollment")
	details.courses = frappe.db.count(
		"LMS Course",
		{
			"published": 1,
			"upcoming": 0,
		},
	)
	details.users = frappe.db.count("User", {"enabled": 1, "name": ["not in", ("Administrator", "Guest")]})
	details.completions = frappe.db.count("LMS Enrollment", {"progress": ["like", "%100%"]})
	details.certifications = frappe.db.count("LMS Certificate", {"published": 1})
	return details


def get_file_info(file_url):
	"""Get file info for the given file URL."""
	file_info = frappe.db.get_value(
		"File", {"file_url": file_url}, ["file_name", "file_size", "file_url"], as_dict=1
	)
	return file_info


@frappe.whitelist(allow_guest=True)
def get_branding():
	"""Get branding details."""
	fields = ["app_name"]
	image_fields = ["banner_image", "footer_logo", "favicon", "app_logo"]
	fields = fields + image_fields
	settings = frappe._dict()

	for field in fields:
		value = frappe.get_cached_value("Website Settings", None, field)
		if field in image_fields and value:
			file_info = get_file_info(value)
			settings.update({field: json.loads(json.dumps(file_info))})
		else:
			settings.update({field: value})

	return settings


@frappe.whitelist()
def get_unsplash_photos(keyword: str = None):
	from lms.unsplash import get_by_keyword, get_list

	if keyword:
		return get_by_keyword(keyword)

	return frappe.cache().get_value("unsplash_photos", generator=get_list)


@frappe.whitelist()
def get_evaluator_details(evaluator: str):
	frappe.only_for("Batch Evaluator")

	if not frappe.db.exists("Google Calendar", {"user": evaluator}):
		calendar = frappe.new_doc("Google Calendar")
		calendar.update({"user": evaluator, "calendar_name": evaluator})
		calendar.insert()
	else:
		calendar = frappe.db.get_value(
			"Google Calendar", {"user": evaluator}, ["name", "authorization_code"], as_dict=1
		)

	if frappe.db.exists("Course Evaluator", {"evaluator": evaluator}):
		doc = frappe.get_doc("Course Evaluator", evaluator)
	else:
		doc = frappe.new_doc("Course Evaluator")
		doc.evaluator = evaluator
		doc.insert()
	for slot in doc.schedule:
		print(slot.start_time, slot.end_time)
	return {
		"slots": doc.as_dict(),
		"calendar": calendar.name,
		"is_authorised": calendar.authorization_code,
	}


@frappe.whitelist()
def get_certified_participants(
	filters: dict = None,
	start: int = 0,
	page_length: int = 40,
	limit_start: int = None,
	limit_page_length: int = None,
):
	if limit_page_length is not None:
		page_length = cint(limit_page_length)
	if limit_start is not None:
		start = cint(limit_start)
	query = get_certification_query(filters)
	query = query.orderby("issue_date", order=frappe.qb.desc).offset(start).limit(page_length)
	participants = query.run(as_dict=True)
	for participant in participants:
		details = get_certified_participant_details(participant.member)
		participant.update(details)
		participant.pop("member", None)

	return participants


def get_certified_participant_details(member: str):
	count = frappe.db.count("LMS Certificate", {"member": member})
	details = frappe.db.get_value(
		"User",
		member,
		["full_name", "user_image", "username", "creation", "headline", "open_to"],
		as_dict=1,
	)
	details["certificate_count"] = count
	return details


def get_certification_query(filters: dict = None):
	Certificate = frappe.qb.DocType("LMS Certificate")
	User = frappe.qb.DocType("User")

	query = (
		frappe.qb.from_(Certificate)
		.select(Certificate.member, fn.Max(Certificate.issue_date).as_("issue_date"))
		.join(User)
		.on(Certificate.member == User.name)
		.where(Certificate.published == 1)
		.where(User.enabled == 1)
		.groupby(Certificate.member)
	)

	if filters:
		for field, value in filters.items():
			if field == "category":
				query = query.where(
					Certificate.course_title.like(f"%{value}%") | Certificate.batch_title.like(f"%{value}%")
				)
			if field == "member_name":
				query = query.where(Certificate.member_name.like(value[1]))
			if field == "open_to_work":
				query = query.where(User.open_to == "Work")
			if field == "hiring":
				query = query.where(User.open_to == "Hiring")
	return query


@frappe.whitelist()
def get_count_of_certified_members(filters: dict = None):
	query = get_certification_query(filters)
	result = query.run(as_dict=True)
	return len(result) or 0


@frappe.whitelist()
def get_certification_categories():
	categories = []
	seen = set()
	docs = frappe.get_all(
		"LMS Certificate",
		filters={
			"published": 1,
		},
		fields=["course_title", "batch_title"],
	)

	for doc in docs:
		category = doc.course_title if doc.course_title else doc.batch_title
		if not category or category in seen:
			continue

		seen.add(category)
		categories.append({"label": category, "value": category})
	return categories


@frappe.whitelist()
def get_all_users():
	frappe.only_for(["Moderator", "Course Creator", "Batch Evaluator"])
	users = frappe.get_all(
		"User",
		{
			"enabled": 1,
		},
		["name", "full_name", "user_image"],
	)

	return {user.name: user for user in users}


@frappe.whitelist()
def get_faculty_users():
	# Student mentions are for evaluation questions and replies, so only
	# enabled Batch Evaluators should be available in the @ picker.
	users_with_roles = frappe.get_all(
		"Has Role",
		filters={"role": "Batch Evaluator", "parenttype": "User"},
		pluck="parent",
		distinct=True,
	)
	users_with_roles = [
		user for user in users_with_roles if user not in ("Administrator", "Guest")
	]

	users = frappe.get_all(
		"User",
		filters={
			"enabled": 1,
			"name": ["in", users_with_roles],
		},
		fields=["name", "full_name", "user_image"],
		order_by="full_name asc",
	)

	return {user.name: user for user in users}


@frappe.whitelist(allow_guest=True)
def get_sidebar_settings():
	lms_settings = frappe.get_single("LMS Settings")
	if frappe.session.user == "Guest" and not lms_settings.allow_guest_access:
		return []

	sidebar_items = frappe._dict()
	items = [
		"courses",
		"batches",
		"certifications",
		"jobs",
		"statistics",
		"notifications",
		"programming_exercises",
	]
	for item in items:
		sidebar_items[item] = lms_settings.get(item)

	if len(lms_settings.sidebar_items):
		web_pages = frappe.get_all(
			"LMS Sidebar Item",
			{"parenttype": "LMS Settings", "parentfield": "sidebar_items"},
			["web_page", "route", "title as label", "icon", "name"],
		)
		for page in web_pages:
			page.to = page.route

		sidebar_items.web_pages = web_pages

	return sidebar_items


@frappe.whitelist()
def update_sidebar_item(webpage: str, icon: str):
	frappe.only_for("Moderator")
	filters = {
		"web_page": webpage,
		"parenttype": "LMS Settings",
		"parentfield": "sidebar_items",
		"parent": "LMS Settings",
	}

	if frappe.db.exists("LMS Sidebar Item", filters):
		frappe.db.set_value("LMS Sidebar Item", filters, "icon", icon)
	else:
		doc = frappe.new_doc("LMS Sidebar Item")
		doc.update(filters)
		doc.icon = icon
		doc.insert()


@frappe.whitelist()
def delete_sidebar_item(webpage: str):
	frappe.only_for("Moderator")
	return frappe.db.delete(
		"LMS Sidebar Item",
		{
			"web_page": webpage,
			"parenttype": "LMS Settings",
			"parentfield": "sidebar_items",
			"parent": "LMS Settings",
		},
	)


@frappe.whitelist()
def delete_lesson(lesson: str, chapter: str):
	course = frappe.db.get_value("Course Chapter", chapter, "course")
	if not can_modify_course(course):
		frappe.throw(_("You do not have permission to delete this lesson."), frappe.PermissionError)
	ensure_course_unlocked(course)

	lessons = frappe.get_all(
		"Lesson Reference",
		{"parent": chapter},
		pluck="lesson",
		order_by="idx",
	)
	lessons.remove(lesson)
	frappe.db.delete("Lesson Reference", {"parent": chapter, "lesson": lesson})
	update_index(lessons, chapter)

	frappe.db.delete("LMS Course Progress", {"lesson": lesson})
	frappe.delete_doc("Course Lesson", lesson)


@frappe.whitelist()
def update_lesson_index(lesson: str, sourceChapter: str, targetChapter: str, idx: int):
	course = frappe.db.get_value("Course Chapter", sourceChapter, "course")
	if not can_modify_course(course):
		frappe.throw(_("You do not have permission to modify this lesson."), frappe.PermissionError)
	ensure_course_unlocked(course)

	hasMoved = sourceChapter == targetChapter
	update_source_chapter(lesson, sourceChapter, idx, hasMoved)
	if not hasMoved:
		update_target_chapter(lesson, targetChapter, idx)


def update_source_chapter(lesson: str, chapter: str, idx: int, hasMoved: bool = False):
	lessons = frappe.get_all(
		"Lesson Reference",
		{
			"parent": chapter,
		},
		pluck="lesson",
		order_by="idx",
	)

	lessons.remove(lesson)
	if not hasMoved:
		frappe.db.delete("Lesson Reference", {"parent": chapter, "lesson": lesson})
	else:
		lessons.insert(idx, lesson)

	update_index(lessons, chapter)


def update_target_chapter(lesson: str, chapter: str, idx: int):
	lessons = frappe.get_all(
		"Lesson Reference",
		{
			"parent": chapter,
		},
		pluck="lesson",
		order_by="idx",
	)

	lessons.insert(idx, lesson)
	new_lesson_reference = frappe.new_doc("Lesson Reference")
	new_lesson_reference.update(
		{
			"lesson": lesson,
			"parent": chapter,
			"parenttype": "Course Chapter",
			"parentfield": "lessons",
		}
	)
	new_lesson_reference.insert()
	update_index(lessons, chapter)


def update_index(lessons: list, chapter: str):
	for row in lessons:
		frappe.db.set_value(
			"Lesson Reference", {"lesson": row, "parent": chapter}, "idx", lessons.index(row) + 1
		)


@frappe.whitelist()
def update_chapter_index(chapter: str, course: str, idx: int):
	"""Update the index of a chapter within a course"""

	if not can_modify_course(course):
		frappe.throw(_("You do not have permission to modify this chapter."), frappe.PermissionError)
	ensure_course_unlocked(course)

	chapters = frappe.get_all(
		"Chapter Reference",
		{"parent": course},
		pluck="chapter",
		order_by="idx",
	)

	if chapter in chapters:
		chapters.remove(chapter)

	chapters.insert(idx, chapter)

	for i, chapter_name in enumerate(chapters):
		frappe.db.set_value("Chapter Reference", {"chapter": chapter_name, "parent": course}, "idx", i + 1)


# ---------------------------------------------------------------------------
# Course modules — an optional grouping level above chapters/sessions, so a
# course with 60+ sessions can be navigated as a handful of collapsible groups.
#
# The grouping is deliberately a thin layer: `Chapter Reference.idx` stays the
# one source of session order (a lesson URL is built from it), and a module only
# decides how that order is chunked. A course with no modules keeps behaving
# exactly as it did before, and so does a session that belongs to none.
# ---------------------------------------------------------------------------


def assert_can_modify_course(course: str):
	if not can_modify_course(course):
		frappe.throw(_("You do not have permission to modify this course."), frappe.PermissionError)
	ensure_course_unlocked(course)


def get_module_order(course: str) -> list:
	"""Module names in the order they appear in the course outline."""
	return frappe.get_all("Module Reference", {"parent": course}, pluck="module", order_by="idx")


def resequence_chapters(course: str, moved: str = None, module: str = None, idx: int = 0):
	"""Renumber a course's sessions so each module's sessions sit together.

	The resulting order is: every module in course order carrying its own
	sessions in their current relative order, then ungrouped sessions last.
	Passing `moved` additionally lifts that session out of wherever it is and
	drops it at position `idx` of `module` (None = the ungrouped group).
	"""
	chapters = frappe.get_all("Chapter Reference", {"parent": course}, pluck="chapter", order_by="idx")
	if not chapters:
		return

	module_of = dict(
		frappe.get_all(
			"Course Chapter",
			{"name": ("in", chapters)},
			["name", "module"],
			as_list=True,
		)
	)

	# One bucket per module (in course order) plus a trailing bucket for the
	# sessions that belong to no module — new sessions land there, and so does
	# every session of a course that was never organised.
	order = get_module_order(course)
	buckets = {name: [] for name in order}
	ungrouped = []
	for chapter in chapters:
		if moved and chapter == moved:
			continue
		buckets.get(module_of.get(chapter), ungrouped).append(chapter)

	if moved:
		target = buckets.get(module) if module else ungrouped
		if target is None:  # module isn't on this course — treat as ungrouped
			target = ungrouped
		target.insert(max(0, cint(idx)), moved)

	sequenced = [c for name in order for c in buckets[name]] + ungrouped
	for i, chapter in enumerate(sequenced):
		frappe.db.set_value("Chapter Reference", {"chapter": chapter, "parent": course}, "idx", i + 1)


@frappe.whitelist()
def upsert_module(course: str, title: str, name: str = None, description: str = None) -> dict:
	"""Create a module on a course, or rename/redescribe an existing one."""
	if not isinstance(course, str) or not isinstance(title, str):
		frappe.throw(_("course and title must be strings"))
	title = title.strip()
	if not title:
		frappe.throw(_("Title is required"))

	assert_can_modify_course(course)

	if name:
		module = frappe.get_doc("Course Module", name)
		if module.course != course:
			frappe.throw(_("Module {0} does not belong to this course.").format(name))
		module.title = title
		module.description = description
		module.save(ignore_permissions=True)
	else:
		module = frappe.new_doc("Course Module")
		module.update({"course": course, "title": title, "description": description})
		module.save(ignore_permissions=True)

		# Append the ordering row directly rather than saving LMS Course: the
		# course's own save hooks can raise on unrelated validations and would
		# fail an operation that has already succeeded (same reasoning as
		# `upsert_chapter`).
		ref = frappe.new_doc("Module Reference")
		ref.update(
			{
				"module": module.name,
				"parent": course,
				"parenttype": "LMS Course",
				"parentfield": "modules",
				"idx": frappe.db.count("Module Reference", {"parent": course, "parenttype": "LMS Course"}) + 1,
			}
		)
		ref.insert(ignore_permissions=True)

	return {"name": module.name, "title": module.title, "description": module.description}


@frappe.whitelist()
def delete_module(module: str) -> dict:
	"""Delete a module. Its sessions survive — they just become ungrouped."""
	course = frappe.db.get_value("Course Module", module, "course")
	if not course:
		frappe.throw(_("Module {0} not found.").format(module), frappe.DoesNotExistError)

	assert_can_modify_course(course)

	# `CourseModule.on_trash` unlinks the sessions and drops the ordering row.
	frappe.delete_doc("Course Module", module, ignore_permissions=True)

	modules = get_module_order(course)
	for i, name in enumerate(modules):
		frappe.db.set_value("Module Reference", {"parent": course, "module": name}, "idx", i + 1)
	resequence_chapters(course)
	return {"course": course}


@frappe.whitelist()
def update_module_index(module: str, course: str, idx: int) -> dict:
	"""Move a module to position `idx` (0-based) in the course outline.

	Sessions follow their module, so this renumbers them too — the outline and
	the session numbering never disagree.
	"""
	assert_can_modify_course(course)

	modules = get_module_order(course)
	if module in modules:
		modules.remove(module)
	modules.insert(max(0, cint(idx)), module)

	for i, name in enumerate(modules):
		frappe.db.set_value("Module Reference", {"parent": course, "module": name}, "idx", i + 1)

	resequence_chapters(course)
	return {"course": course}


@frappe.whitelist()
def update_chapter_placement(course: str, chapter: str, module: str = None, idx: int = 0) -> dict:
	"""Put a session into a module (or none) at position `idx` within it."""
	assert_can_modify_course(course)

	if frappe.db.get_value("Chapter Reference", {"parent": course, "chapter": chapter}) is None:
		frappe.throw(_("Chapter {0} is not part of this course.").format(chapter))

	if module:
		if frappe.db.get_value("Course Module", module, "course") != course:
			frappe.throw(_("Module {0} does not belong to this course.").format(module))

	frappe.db.set_value("Course Chapter", chapter, "module", module or None)
	resequence_chapters(course, moved=chapter, module=module or None, idx=idx)
	return {"chapter": chapter, "module": module or None}


@frappe.whitelist()
def auto_create_modules(
	course: str, chapters_per_module: int, title_prefix: str = None, replace_existing: bool = False
) -> dict:
	"""Split a course's existing sessions into modules of a chosen size.

	This is the migration path for courses that predate modules: it walks the
	sessions in their current order and slices them into groups, so no session
	changes position and no lesson URL changes. The group size is the caller's
	choice — nothing about it is fixed in code.
	"""
	assert_can_modify_course(course)

	size = cint(chapters_per_module)
	if size < 1:
		frappe.throw(_("A module must hold at least one session."))

	if cint(replace_existing):
		for module in get_module_order(course):
			frappe.delete_doc("Course Module", module, ignore_permissions=True)

	chapters = frappe.get_all("Chapter Reference", {"parent": course}, pluck="chapter", order_by="idx")
	if not chapters:
		return {"modules": [], "chapters_organised": 0}

	# Only sessions that aren't already in a module get organised, so running
	# this again after adding sessions tops up the structure instead of
	# scrambling the grouping an author has already curated.
	grouped = set(
		frappe.get_all("Course Chapter", {"name": ("in", chapters), "module": ("is", "set")}, pluck="name")
	)
	pending = [c for c in chapters if c not in grouped]
	if not pending:
		return {"modules": [], "chapters_organised": 0}

	prefix = (title_prefix or _("Module")).strip() or _("Module")
	created = []
	start = len(get_module_order(course))
	for offset in range(0, len(pending), size):
		module = upsert_module(course, f"{prefix} {start + len(created) + 1}")
		for chapter in pending[offset : offset + size]:
			frappe.db.set_value("Course Chapter", chapter, "module", module["name"])
		created.append(module)

	resequence_chapters(course)
	return {"modules": created, "chapters_organised": len(pending)}


@frappe.whitelist()
def get_members(start: int = 0, search: str = None):
	frappe.only_for(["Moderator"])
	filters = {"enabled": 1, "name": ["not in", ["Administrator", "Guest"]]}
	or_filters = {}

	if search:
		or_filters["full_name"] = ["like", f"%{search}%"]
		or_filters["email"] = ["like", f"%{search}%"]

	members = frappe.get_all(
		"User",
		filters=filters,
		fields=["name", "full_name", "user_image", "username", "last_active"],
		or_filters=or_filters,
		page_length=20,
		start=start,
	)

	for member in members:
		roles = frappe.get_all(
			"Has Role",
			{
				"parent": member.name,
				"parenttype": "User",
			},
			pluck="role",
		)
		member.roles = [role for role in LMS_ROLES if role in roles]

	return members


def check_app_permission():
	"""Check if the user has permission to access the app."""
	if frappe.session.user == "Administrator":
		return True

	return has_lms_role()


@frappe.whitelist()
def save_evaluation_details(
	member: str,
	course: str,
	date_value: str,
	start_time: str,
	end_time: str,
	status: str,
	batch_name: str = None,
	rating: float = 0,
	summary: str = None,
):
	"""
	Save evaluation details for a member against a course.
	"""
	frappe.only_for(["Batch Evaluator", "Moderator"])
	assigned_evaluator = get_evaluator(course, batch_name)
	if not has_moderator_role() and frappe.session.user != assigned_evaluator:
		frappe.throw(
			_("You are not the assigned evaluator for this course and batch."),
			frappe.PermissionError,
		)
	evaluator = assigned_evaluator or frappe.session.user

	evaluation = frappe.db.exists("LMS Certificate Evaluation", {"member": member, "course": course})

	details = {
		"date": date_value,
		"start_time": start_time,
		"end_time": end_time,
		"status": status,
		"rating": rating / 5,
		"summary": summary,
		"batch_name": batch_name,
	}

	if evaluation:
		frappe.db.set_value("LMS Certificate Evaluation", evaluation, details)
		return evaluation
	else:
		doc = frappe.new_doc("LMS Certificate Evaluation")
		details.update(
			{
				"member": member,
				"course": course,
				"evaluator": evaluator,
			}
		)
		doc.update(details)
		doc.insert()
		return doc.name


@frappe.whitelist()
def save_certificate_details(
	member: str,
	issue_date: str,
	template: str,
	course: str = None,
	batch_name: str = None,
	expiry_date: str = None,
	published: bool = True,
):
	"""
	Save certificate details for a member against a course.
	"""
	frappe.only_for(["Batch Evaluator", "Moderator"])
	assigned_evaluator = get_evaluator(course, batch_name)
	if not has_moderator_role() and frappe.session.user != assigned_evaluator:
		frappe.throw(
			_("You are not the assigned evaluator for this course and batch."),
			frappe.PermissionError,
		)
	evaluator = assigned_evaluator or frappe.session.user

	certificate = frappe.db.exists("LMS Certificate", {"member": member, "course": course})

	details = {
		"published": published,
		"issue_date": issue_date,
		"expiry_date": expiry_date,
		"template": template,
		"batch_name": batch_name,
	}

	if certificate:
		frappe.db.set_value("LMS Certificate", certificate, details)
		return certificate
	else:
		doc = frappe.new_doc("LMS Certificate")
		details.update(
			{
				"member": member,
				"course": course,
				"evaluator": evaluator,
			}
		)
		doc.update(details)
		doc.insert()
		return doc.name


@frappe.whitelist()
def delete_documents(doctype: str, documents: list):
	frappe.only_for("Moderator")
	meta = frappe.get_meta(doctype)
	non_lms_allowed = ["Payment Gateway", "Email Template"]
	if meta.module != "LMS" and doctype not in non_lms_allowed:
		frappe.throw(_("Deletion not allowed for {0}").format(doctype))
	for doc in documents:
		if not isinstance(doc, str) or not doc.strip():
			frappe.throw(_("Invalid document name"))
		frappe.delete_doc(doctype, doc)


@frappe.whitelist()
def get_payment_gateway_details(payment_gateway: str):
	frappe.only_for("Moderator")
	gateway = frappe.get_doc("Payment Gateway", payment_gateway)

	if gateway.gateway_controller is None:
		try:
			data = frappe.get_doc(f"{payment_gateway} Settings").as_dict()
			meta = frappe.get_meta(f"{payment_gateway} Settings").fields
			doctype = f"{payment_gateway} Settings"
			docname = f"{payment_gateway} Settings"
		except Exception:
			frappe.throw(_("{0} Settings not found").format(payment_gateway))
	else:
		try:
			data = frappe.get_doc(gateway.gateway_settings, gateway.gateway_controller).as_dict()
			meta = frappe.get_meta(gateway.gateway_settings).fields
			doctype = gateway.gateway_settings
			docname = gateway.gateway_controller
		except Exception:
			frappe.throw(_("{0} Settings not found").format(payment_gateway))

	gateway_fields = get_transformed_fields(meta, data)

	return {
		"fields": gateway_fields,
		"data": data,
		"doctype": doctype,
		"docname": docname,
	}


def get_transformed_fields(meta: list, data: dict = None):
	transformed_fields = []
	for row in meta:
		if row.fieldtype not in ["Column Break", "Section Break"]:
			if row.fieldtype in ["Attach", "Attach Image"]:
				fieldtype = "Upload"
				if data and data.get(row.fieldname):
					data[row.fieldname] = get_file_info(data.get(row.fieldname))
			elif row.fieldtype == "Check":
				fieldtype = "checkbox"
			else:
				fieldtype = row.fieldtype

			field = {
				"label": row.label,
				"name": row.fieldname,
				"type": fieldtype,
			}

			if row.reqd:
				field["reqd"] = 1

			if row.options:
				field["options"] = row.options

			if row.default:
				field["default"] = row.default

			if row.description:
				field["description"] = row.description

			transformed_fields.append(field)

	return transformed_fields


@frappe.whitelist()
def get_new_gateway_fields(doctype: str):
	frappe.only_for("Moderator")
	try:
		meta = frappe.get_meta(doctype).fields
	except Exception:
		frappe.throw(_("{0} not found").format(doctype))

	transformed_fields = get_transformed_fields(meta)

	return transformed_fields


@frappe.whitelist()
def get_announcements(batch: str):
	roles = frappe.get_roles()
	is_batch_student = frappe.db.exists(
		"LMS Batch Enrollment", {"batch": batch, "member": frappe.session.user}
	)
	is_admin = "Moderator" in roles or "Batch Evaluator" in roles or batch in get_coordinator_batches()

	if not (is_batch_student or is_admin):
		frappe.throw(
			_("You do not have permission to access announcements for this batch."), frappe.PermissionError
		)

	communications = frappe.get_all(
		"Communication",
		filters={
			"reference_doctype": "LMS Batch",
			"reference_name": batch,
		},
		fields=[
			"subject",
			"content",
			"recipients",
			"cc",
			"communication_date",
			"sender",
			"sender_full_name",
		],
		order_by="communication_date desc",
	)

	for communication in communications:
		communication.image = frappe.get_cached_value("User", communication.sender, "user_image")

	return communications


@frappe.whitelist()
def delete_course(course: str):
	if not can_modify_course(course):
		frappe.throw(_("You do not have permission to delete this course."), frappe.PermissionError)
	ensure_course_unlocked(course)

	frappe.db.delete("LMS Enrollment", {"course": course})
	frappe.db.delete("LMS Course Progress", {"course": course})
	frappe.db.delete("LMS Certificate", {"course": course})
	frappe.db.delete("Batch Course", {"course": course})
	frappe.db.delete("LMS Course Review", {"course": course})
	frappe.db.delete("LMS Course Coordinator", {"course": course})
	frappe.db.delete("LMS Course Creator", {"course": course})
	frappe.db.set_value("LMS Quiz", {"course": course}, {"course": None, "lesson": None})
	frappe.db.set_value("LMS Quiz Submission", {"course": course}, "course", None)

	chapters = frappe.get_all("Course Chapter", {"course": course}, pluck="name")
	frappe.db.delete("Chapter Reference", {"parent": course})

	for chapter in chapters:
		lessons = frappe.get_all("Course Lesson", {"chapter": chapter}, pluck="name")

		frappe.db.delete("Lesson Reference", {"parent": chapter})

		for lesson in lessons:
			topics = frappe.get_all(
				"Discussion Topic",
				{"reference_doctype": "Course Lesson", "reference_docname": lesson},
				pluck="name",
			)

			for topic in topics:
				frappe.db.delete("Discussion Reply", {"topic": topic})
				frappe.db.delete("Discussion Topic", topic)

			frappe.delete_doc("Course Lesson", lesson)

	for chapter in chapters:
		frappe.delete_doc("Course Chapter", chapter)

	frappe.delete_doc("LMS Course", course)


@frappe.whitelist()
def delete_batch(batch: str):
	# A coordinator can list themselves as a batch instructor, which must not let them delete it.
	if not can_modify_batch(batch) or is_scoped_coordinator():
		frappe.throw(_("You do not have permission to delete this batch."), frappe.PermissionError)

	frappe.db.delete("LMS Batch Enrollment", {"batch": batch})
	frappe.db.delete("Batch Course", {"parent": batch, "parenttype": "LMS Batch"})
	frappe.db.delete("LMS Assessment", {"parent": batch, "parenttype": "LMS Batch"})
	frappe.db.delete("LMS Batch Timetable", {"parent": batch, "parenttype": "LMS Batch"})
	frappe.db.delete("LMS Batch Feedback", {"batch": batch})
	delete_batch_discussions(batch)
	frappe.db.delete("LMS Batch", batch)


def delete_batch_discussions(batch: str):
	topics = frappe.get_all(
		"Discussion Topic",
		{"reference_doctype": "LMS Batch", "reference_docname": batch},
		pluck="name",
	)

	for topic in topics:
		frappe.db.delete("Discussion Reply", {"topic": topic})
		frappe.db.delete("Discussion Topic", topic)


def give_discussions_permission():
	doctypes = ["Discussion Topic", "Discussion Reply"]
	roles = ["LMS Student", "Course Creator", "Moderator", "Batch Evaluator", COORDINATOR_ROLE]
	for doctype in doctypes:
		for role in roles:
			if not frappe.db.exists("Custom DocPerm", {"parent": doctype, "role": role}):
				frappe.get_doc(
					{
						"doctype": "Custom DocPerm",
						"parent": doctype,
						"role": role,
						"read": 1,
						"write": 1,
						"create": 1,
						"delete": 1,
						"if_owner": 0 if role == "Moderator" else 1,
					}
				).save()


@frappe.whitelist()
def upsert_chapter(
	title: str,
	course: str,
	is_scorm_package: bool,
	scorm_package: dict = None,
	name: str = None,
	instructors: list = None,
	status: str = None,
):
	if not isinstance(title, str):
		frappe.throw(_("title must be a string"))
	if not isinstance(course, str):
		frappe.throw(_("course must be a string"))
	if name is not None and not isinstance(name, str):
		frappe.throw(_("name must be a string"))

	if not can_modify_course(course):
		frappe.throw(_("You do not have permission to modify this chapter."), frappe.PermissionError)
	ensure_course_unlocked(course)

	is_scorm_package = cint(is_scorm_package)
	values = frappe._dict({"title": title, "course": course, "is_scorm_package": is_scorm_package})

	# Same rule as `status` below: only replace the instructor list when the
	# caller actually sent one, so a partial update (a rename, say) doesn't
	# silently unassign everyone teaching the session. An explicit empty list
	# still clears it.
	if instructors is not None:
		values.instructors = parse_chapter_instructors(instructors)

	# Only carry a status through when the caller sent one, so editing a
	# chapter never disturbs whether it is live. New chapters left without one
	# fall through to CourseChapter.before_insert, i.e. Draft.
	if status:
		values.status = validate_chapter_status(status)

	if is_scorm_package:
		scorm_package = frappe._dict(scorm_package)
		extract_path = extract_package(course, title, scorm_package)

		values.update(
			{
				"scorm_package": scorm_package.name,
				"scorm_package_path": extract_path.split("public")[1],
				"manifest_file": get_manifest_file(extract_path).split("public")[1],
				"launch_file": get_launch_file(extract_path).split("public")[1],
			}
		)

	if name:
		chapter = frappe.get_doc("Course Chapter", name)
		chapter.update(values)
		chapter.flags.ignore_links = True  # permission check already done above
		chapter.save(ignore_permissions=True)
	else:
		chapter = frappe.new_doc("Course Chapter")
		chapter.update(values)
		chapter.flags.ignore_links = True  # permission check already done above
		chapter.save(ignore_permissions=True)

		# Link the new chapter into the course outline by inserting the
		# Chapter Reference child row directly — avoids triggering the full
		# LMS Course before/after-save hooks which can raise errors even
		# though the chapter itself saved successfully (causing a spurious
		# error toast on the frontend while the chapter was already created).
		# NOTE: frappe.db.get_value does not support SQL aggregate functions
		# as strings; use count() to get the current number of references
		# (equivalent to MAX(idx) since indices are sequential).
		existing_count = frappe.db.count(
			"Chapter Reference",
			{"parent": course, "parenttype": "LMS Course"},
		)
		ref = frappe.new_doc("Chapter Reference")
		ref.update(
			{
				"chapter": chapter.name,
				"parent": course,
				"parenttype": "LMS Course",
				"parentfield": "chapters",
				"idx": existing_count + 1,
			}
		)
		ref.insert(ignore_permissions=True)

	if is_scorm_package and not len(chapter.lessons):
		add_lesson(title, chapter.name, course, 1)

	return {"name": chapter.name, "title": chapter.title, "status": chapter.status}


CHAPTER_STATUSES = ("Draft", "Published")


def validate_chapter_status(status: str) -> str:
	if status not in CHAPTER_STATUSES:
		frappe.throw(_("Status must be one of {0}.").format(", ".join(CHAPTER_STATUSES)))
	return status


@frappe.whitelist()
def set_chapter_status(chapter: str, status: str) -> dict:
	"""Publish or unpublish a single chapter of an already published course.

	Publishing releases just this chapter to enrolled learners; every other
	chapter, and the course itself, is left exactly as it was.
	"""
	if not isinstance(chapter, str):
		frappe.throw(_("chapter must be a string"))
	status = validate_chapter_status(status)

	course = frappe.db.get_value("Course Chapter", chapter, "course")
	if not course:
		frappe.throw(_("Chapter {0} not found.").format(chapter), frappe.DoesNotExistError)

	if not can_modify_course(course):
		frappe.throw(_("You do not have permission to modify this chapter."), frappe.PermissionError)
	ensure_course_unlocked(course)

	frappe.db.set_value("Course Chapter", chapter, "status", status)
	return {"name": chapter, "status": status}


def extract_package(course: str, title: str, scorm_package: dict):
	package = frappe.get_doc("File", scorm_package.name)
	zip_path = package.get_full_path()
	scorm_root = os.path.realpath(frappe.get_site_path("public", "scorm"))
	extract_path = frappe.get_site_path("public", "scorm", course, title)

	if not os.path.realpath(extract_path).startswith(scorm_root + os.sep):
		frappe.throw(_("Invalid course or chapter name"))

	with zipfile.ZipFile(zip_path, "r") as zf:
		dest = os.path.realpath(extract_path)
		for name in zf.namelist():
			target = os.path.realpath(os.path.join(extract_path, name))
			if not target.startswith(dest + os.sep) and target != dest:
				frappe.throw(_("Invalid file path in package"))
		zf.extractall(extract_path)

	return extract_path


def check_for_malicious_code(zip_path):
	suspicious_patterns = [
		# Unsafe inline JavaScript
		r'on(click|load|mouseover|error|submit|focus|blur|change|keyup|keydown|keypress|resize)=".*?"',  # Inline event handlers (e.g., onerror, onclick)
		r'<script.*?src=["\']http',  # External script tags
		r"eval\(",  # Usage of eval()
		r"Function\(",  # Usage of Function constructor
		r"(btoa|atob)\(",  # Base64 encoding/decoding
		# Dangerous XML patterns
		r"<!ENTITY",  # XXE-related
		r"<\?xml-stylesheet .*?>",  # External stylesheets in XML
	]

	with zipfile.ZipFile(zip_path, "r") as zf:
		for file_name in zf.namelist():
			if file_name.endswith((".html", ".js", ".xml")):
				with zf.open(file_name) as file:
					content = file.read().decode("utf-8", errors="ignore")
					for pattern in suspicious_patterns:
						if re.search(pattern, content):
							frappe.throw(_("Suspicious pattern found in {0}: {1}").format(file_name, pattern))


def get_manifest_file(extract_path: str):
	manifest_file = None
	for root, _dirs, files in os.walk(extract_path):
		for file in files:
			if file == "imsmanifest.xml":
				manifest_file = os.path.join(root, file)
				break
		if manifest_file:
			break
	return manifest_file


def get_launch_file(extract_path: str):
	launch_file = None
	manifest_file = get_manifest_file(extract_path)

	if manifest_file:
		with open(manifest_file) as file:
			data = file.read()
			dom = parseString(data)
			resource = dom.getElementsByTagName("resource")
			for res in resource:
				if (
					res.getAttribute("adlcp:scormtype") == "sco"
					or res.getAttribute("adlcp:scormType") == "sco"
				):
					launch_file = res.getAttribute("href")
					break

		if launch_file:
			launch_file = os.path.join(os.path.dirname(manifest_file), launch_file)

	return launch_file


def add_lesson(title: str, chapter: str, course: str, idx: int):
	lesson = frappe.new_doc("Course Lesson")
	lesson.update(
		{
			"title": title,
			"chapter": chapter,
			"course": course,
		}
	)
	lesson.insert()

	lesson_reference = frappe.new_doc("Lesson Reference")
	lesson_reference.update(
		{
			"lesson": lesson.name,
			"idx": idx,
			"parent": chapter,
			"parenttype": "Course Chapter",
			"parentfield": "lessons",
		}
	)
	lesson_reference.insert()


@frappe.whitelist()
def delete_chapter(chapter: str):
	course = frappe.db.get_value("Course Chapter", chapter, "course")
	if not can_modify_course(course):
		frappe.throw(_("You do not have permission to delete this chapter."), frappe.PermissionError)
	ensure_course_unlocked(course)

	chapterInfo = frappe.db.get_value(
		"Course Chapter", chapter, ["is_scorm_package", "scorm_package_path"], as_dict=True
	)

	if chapterInfo.is_scorm_package:
		delete_scorm_package(chapterInfo.scorm_package_path)

	course = frappe.db.get_value("Chapter Reference", {"chapter": chapter}, "parent")

	frappe.db.delete("Chapter Reference", {"chapter": chapter})
	frappe.db.delete("Lesson Reference", {"parent": chapter})
	frappe.db.delete("Course Lesson", {"chapter": chapter})
	# The chapter row goes out via raw SQL rather than frappe.delete_doc, so
	# every child table has to be cleared here — instructors included, or the
	# session's rows outlive it in `Course Instructor`.
	frappe.db.delete("Course Instructor", {"parent": chapter, "parenttype": "Course Chapter"})
	frappe.db.delete("Course Chapter", chapter)

	# reset chapter reference index after deletion
	if course:
		chapters = frappe.get_all(
			"Chapter Reference", filters={"parent": course}, fields=["name"], order_by="idx asc"
		)

		i = 1
		for chapter in chapters:
			frappe.db.set_value("Chapter Reference", chapter.name, "idx", i)
			i += 1


def delete_scorm_package(scorm_package_path: str):
	scorm_package_path = frappe.get_site_path("public", scorm_package_path[1:])
	if os.path.exists(scorm_package_path):
		shutil.rmtree(scorm_package_path)


@frappe.whitelist()
def mark_lesson_progress(course: str, chapter_number: int, lesson_number: int):
	chapter_name = frappe.get_value("Chapter Reference", {"parent": course, "idx": chapter_number}, "chapter")
	lesson_name = frappe.get_value(
		"Lesson Reference", {"parent": chapter_name, "idx": lesson_number}, "lesson"
	)
	save_progress(lesson_name, course)


@frappe.whitelist()
def get_heatmap_data(member: str, base_days: int = 200):
	if not (has_course_instructor_role() or has_moderator_role() or has_evaluator_role()):
		frappe.throw(_("You do not have permission to access heatmap data."), frappe.PermissionError)

	base_date, start_date, number_of_days, days = calculate_date_ranges(base_days)
	date_count = initialize_date_count(days)

	lesson_completions, quiz_submissions, assignment_submissions = fetch_activity_data(member, start_date)
	count_dates(lesson_completions, date_count)
	count_dates(quiz_submissions, date_count)
	count_dates(assignment_submissions, date_count)

	heatmap_data, labels, total_activities, weeks = prepare_heatmap_data(
		start_date, number_of_days, date_count
	)

	return {
		"heatmap_data": heatmap_data,
		"labels": labels,
		"total_activities": total_activities,
		"weeks": weeks,
	}


def calculate_date_ranges(base_days: int):
	today = format_date(now(), "YYYY-MM-dd")
	day_today = get_datetime(today).strftime("%w")
	padding_end = 6 - cint(day_today)

	base_date = add_days(today, -base_days)
	day_of_base_date = cint(get_datetime(base_date).strftime("%w"))
	start_date = add_days(base_date, -day_of_base_date)
	number_of_days = base_days + day_of_base_date + padding_end
	days = [add_days(start_date, i) for i in range(number_of_days + 1)]

	return base_date, start_date, number_of_days, days


def initialize_date_count(days: list):
	return {format_date(day, "YYYY-MM-dd"): 0 for day in days}


def fetch_activity_data(member: str, start_date: str):
	lesson_completions = frappe.get_all(
		"LMS Course Progress",
		fields=["creation"],
		filters={"member": member, "creation": [">=", start_date], "status": "Complete"},
	)

	quiz_submissions = frappe.get_all(
		"LMS Quiz Submission",
		fields=["creation"],
		filters={"member": member, "creation": [">=", start_date]},
	)

	assignment_submissions = frappe.get_all(
		"LMS Assignment Submission",
		fields=["creation"],
		filters={"member": member, "creation": [">=", start_date]},
	)

	return lesson_completions, quiz_submissions, assignment_submissions


def count_dates(data: list, date_count: dict):
	for entry in data:
		date_value = format_date(entry.creation, "YYYY-MM-dd")
		if date_value in date_count:
			date_count[date_value] += 1


def prepare_heatmap_data(start_date: str, number_of_days: int, date_count: dict):
	days_of_week = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
	heatmap_data = {day: [] for day in days_of_week}
	week_count = -(number_of_days // -7)
	labels = [None] * week_count
	last_seen_month = None
	sorted_dates = sorted(date_count.keys())

	for date_value in sorted_dates:
		activity_count = date_count[date_value]
		day_of_week = get_datetime(date_value).strftime("%a")
		current_month = get_datetime(date_value).strftime("%b")
		column_index = get_week_difference(start_date, date_value)

		if 0 <= column_index < week_count:
			heatmap_data[day_of_week].append(
				{
					"date": date_value,
					"count": activity_count,
					"label": f"{activity_count} activities on {format_date(date_value, 'dd MMM')}",
				}
			)

			if last_seen_month != current_month:
				labels[column_index] = current_month
				last_seen_month = current_month

	for index, label in enumerate(labels):
		if not label:
			labels[index] = ""

	formatted_heatmap_data = [{"name": day, "data": heatmap_data[day]} for day in days_of_week]

	total_activities = sum(date_count.values())
	return formatted_heatmap_data, labels, total_activities, week_count


def get_week_difference(start_date: str, current_date: str) -> int:
	diff_in_days = date_diff(current_date, start_date)
	return diff_in_days // 7


@frappe.whitelist()
def get_notifications(filters: dict = None):
	filters = frappe._dict(filters or {})
	filters.for_user = frappe.session.user
	notifications = frappe.get_all(
		"Notification Log",
		filters,
		[
			"subject",
			"from_user",
			"link",
			"read",
			"name",
			"creation",
			"document_type",
			"document_name",
			"type",
			"email_content",
		],
		order_by="creation desc",
	)

	for notification in notifications:
		notification = update_document_details(notification)
		notification = update_user_details(notification)

	return notifications


def update_user_details(notification: dict) -> dict:
	if (
		notification.document_details
		and len(notification.document_details.get("instructors", []))
		and not is_mention(notification)
	):
		from_user_details = notification.document_details["instructors"][0]
	else:
		from_user_details = frappe.db.get_value(
			"User", notification.from_user, ["full_name", "user_image"], as_dict=1
		)
	notification["from_user_details"] = from_user_details
	return notification


def is_mention(notification: dict) -> bool:
	if notification.type == "Mention":
		return True
	if "mentioned you" in notification.subject.lower():
		return True
	return False


def update_document_details(notification: dict) -> dict:
	if notification.document_type == "LMS Course":
		details = frappe.db.get_value(
			"LMS Course", notification.document_name, ["title", "video_link", "short_introduction"], as_dict=1
		)
		instructors = get_instructors("LMS Course", notification.document_name)
		details["instructors"] = instructors
		notification["document_details"] = details

	elif notification.document_type == "LMS Batch":
		details = frappe.db.get_value(
			"LMS Batch",
			notification.document_name,
			[
				"title",
				"description as short_introduction",
				"video_link",
				"start_date",
				"end_date",
				"start_time",
				"timezone",
			],
			as_dict=1,
		)
		instructors = get_instructors("LMS Batch", notification.document_name)
		details["instructors"] = instructors
		notification["document_details"] = details
	return notification


@frappe.whitelist(allow_guest=True)
def get_lms_settings():
	allowed_fields = [
		"allow_guest_access",
		"prevent_skipping_videos",
		"contact_us_email",
		"contact_us_url",
		"livecode_url",
		"disable_pwa",
		"allow_job_posting",
		"demo_data_present",
		"lesson_dwell_time",
		"enforce_video_completion",
		"enforce_quiz_completion",
		"enforce_assignment_completion",
		"payment_gateway",
	]

	settings = frappe._dict()
	for field in allowed_fields:
		settings[field] = frappe.get_cached_value("LMS Settings", None, field)

	return settings


@frappe.whitelist()
def cancel_evaluation(evaluation: dict):
	evaluation = frappe._dict(evaluation)
	if evaluation.member != frappe.session.user:
		frappe.throw(_("You do not have permission to cancel this evaluation."), frappe.PermissionError)

	if not frappe.db.exists(
		"LMS Certificate Request",
		{
			"name": evaluation.name,
			"member": frappe.session.user,
		},
	):
		frappe.throw(_("You do not have permission to cancel this evaluation."), frappe.PermissionError)

	frappe.db.set_value("LMS Certificate Request", evaluation.name, "status", "Cancelled")
	events = frappe.get_all(
		"Event Participants",
		{
			"email": evaluation.member,
		},
		["parent", "name"],
	)

	for event in events:
		info = frappe.db.get_value("Event", event.parent, ["starts_on", "subject"], as_dict=1)
		date_value = str(info.starts_on).split(" ")[0]

		if date_value == str(evaluation.date.format("YYYY-MM-DD")) and evaluation.member_name in info.subject:
			communication = frappe.db.get_value(
				"Communication",
				{"reference_doctype": "Event", "reference_name": event.parent},
				"name",
			)
			if communication:
				frappe.delete_doc("Communication", communication, ignore_permissions=True)

			frappe.delete_doc("Event Participants", event.name, ignore_permissions=True)
			frappe.delete_doc("Event", event.parent, ignore_permissions=True)


@frappe.whitelist()
def get_certification_details(course: str):
	membership = None
	filters = {"course": course, "member": frappe.session.user}

	if frappe.db.exists("LMS Enrollment", filters):
		membership = frappe.db.get_value(
			"LMS Enrollment",
			filters,
			["name", "purchased_certificate"],
			as_dict=1,
		)

	paid_certificate = frappe.db.get_value("LMS Course", course, "paid_certificate")
	certificate = frappe.db.get_value(
		"LMS Certificate",
		{"member": frappe.session.user, "course": course},
		["name", "template"],
		as_dict=1,
	)

	return {
		"membership": membership,
		"paid_certificate": paid_certificate,
		"certificate": certificate,
	}


@frappe.whitelist()
def save_role(user: str, role: str, value: int):
	frappe.only_for("Moderator")
	if role not in LMS_ROLES:
		frappe.throw(_("You do not have permission to modify this role."), frappe.PermissionError)

	if role == "Batch Evaluator":
		return save_evaluator_role(user, value)

	if cint(value):
		if not frappe.db.exists("Has Role", {"parent": user, "role": role}):
			doc = frappe.new_doc("Has Role")
			doc.parent = user
			doc.parenttype = "User"
			doc.parentfield = "roles"
			doc.role = role
			doc.save(ignore_permissions=True)
	else:
		frappe.db.delete("Has Role", {"parent": user, "role": role})
		if role == COORDINATOR_ROLE:
			frappe.db.delete("LMS Course Coordinator", {"coordinator": user})
	frappe.clear_cache(user=user)
	return True


@frappe.whitelist()
def get_course_coordinator_assignments(user: str) -> list:
	"""Courses assigned to a coordinator, for the member form."""
	frappe.only_for("Moderator")
	return frappe.get_all("LMS Course Coordinator", {"coordinator": user}, pluck="course")


@frappe.whitelist()
def save_course_coordinator_assignments(user: str, courses: list | str) -> list:
	"""Replace the set of courses assigned to a coordinator."""
	frappe.only_for("Moderator")
	courses = set(frappe.parse_json(courses) or [])
	if courses and not has_coordinator_role(user):
		frappe.throw(_("Give this user the Course Coordinator role before assigning courses."))

	current = set(get_course_coordinator_assignments(user))
	if removed := current - courses:
		frappe.db.delete("LMS Course Coordinator", {"coordinator": user, "course": ["in", list(removed)]})
	for course in courses - current:
		frappe.get_doc(
			{"doctype": "LMS Course Coordinator", "coordinator": user, "course": course}
		).insert(ignore_permissions=True)
	return sorted(courses)


@frappe.whitelist()
def get_course_creator_assignments(user: str) -> list:
	"""Courses a Course Creator may edit (created or assigned), for the member form."""
	frappe.only_for("Moderator")
	return frappe.get_all("LMS Course Creator", {"creator": user}, pluck="course")


@frappe.whitelist()
def save_course_creator_assignments(user: str, courses: list | str) -> list:
	"""Replace the set of courses a Course Creator may edit."""
	frappe.only_for("Moderator")
	courses = set(frappe.parse_json(courses) or [])
	if courses and not has_course_instructor_role(user):
		frappe.throw(_("Give this user the Course Creator role before assigning courses."))

	current = set(get_course_creator_assignments(user))
	if removed := current - courses:
		frappe.db.delete("LMS Course Creator", {"creator": user, "course": ["in", list(removed)]})
	for course in courses - current:
		frappe.get_doc({"doctype": "LMS Course Creator", "creator": user, "course": course}).insert(
			ignore_permissions=True
		)
	return sorted(courses)


def save_evaluator_role(user: str, value: int):
	frappe.only_for("Moderator")
	if cint(value):
		if not frappe.db.exists("Has Role", {"parent": user, "role": "Batch Evaluator"}):
			doc = frappe.new_doc("Has Role")
			doc.parent = user
			doc.parenttype = "User"
			doc.parentfield = "roles"
			doc.role = "Batch Evaluator"
			doc.save(ignore_permissions=True)
		if not frappe.db.exists("Course Evaluator", {"evaluator": user}):
			doc = frappe.new_doc("Course Evaluator")
			doc.evaluator = user
			doc.save(ignore_permissions=True)
	else:
		frappe.db.delete("Has Role", {"parent": user, "role": "Batch Evaluator"})
		if frappe.db.exists("Course Evaluator", {"evaluator": user}):
			frappe.db.delete("Course Evaluator", {"evaluator": user})
	frappe.clear_cache(user=user)
	return True


@frappe.whitelist()
def delete_member(user: str):
	frappe.only_for("Moderator")
	if not isinstance(user, str):
		frappe.throw(_("user must be a string"))
	if user in ("Administrator", "Guest", frappe.session.user):
		frappe.throw(_("This user cannot be deleted."), frappe.PermissionError)
	if not frappe.db.exists("User", user):
		frappe.throw(_("User {0} does not exist.").format(user))
	frappe.db.delete("LMS Course Coordinator", {"coordinator": user})
	frappe.db.delete("LMS Course Creator", {"creator": user})
	frappe.delete_doc("User", user, ignore_permissions=True)
	frappe.clear_cache(user=user)
	return True


@frappe.whitelist()
def capture_user_persona(responses: str):
	frappe.only_for("System Manager")
	data = frappe.parse_json(responses)
	data = json.dumps(data)
	response = frappe.integrations.utils.make_post_request(
		"https://school.frappe.io/api/method/capture-persona",
		data={"response": data},
	)
	if response.get("message").get("name"):
		frappe.db.set_single_value("LMS Settings", "persona_captured", True)
	return response


@frappe.whitelist()
def get_meta_info(type: str, route: str):
	if frappe.db.exists("Website Meta Tag", {"parent": f"{type}/{route}"}):
		meta_tags = frappe.get_all(
			"Website Meta Tag",
			{
				"parent": f"{type}/{route}",
			},
			["name", "key", "value"],
		)

		return meta_tags

	return []


@frappe.whitelist()
def update_meta_info(meta_type: str, route: str, meta_tags: list):
	frappe.only_for(["Course Creator", "Batch Evaluator", "Moderator", COORDINATOR_ROLE])
	validate_meta_data_permissions(meta_type, route)
	validate_meta_tags(meta_tags)

	parent_name = f"{meta_type}/{route}"
	for tag in meta_tags:
		existing_tag = frappe.db.exists(
			"Website Meta Tag",
			{
				"parent": parent_name,
				"parenttype": "Website Route Meta",
				"parentfield": "meta_tags",
				"key": tag["key"],
			},
		)
		if existing_tag:
			if not tag.get("value"):
				frappe.db.delete("Website Meta Tag", existing_tag)
				continue
			frappe.db.set_value("Website Meta Tag", existing_tag, "value", tag["value"])
		elif tag.get("value"):
			tag_properties = {
				"parent": parent_name,
				"parenttype": "Website Route Meta",
				"parentfield": "meta_tags",
				"key": tag["key"],
				"value": tag["value"],
			}

			parent_exists = frappe.db.exists("Website Route Meta", parent_name)
			if not parent_exists:
				create_meta(parent_name, tag_properties)
			else:
				create_meta_tag(tag_properties)


def validate_meta_tags(meta_tags: list):
	if not isinstance(meta_tags, list):
		frappe.throw(_("Meta tags should be a list."))
	for tag in meta_tags:
		if tag.get("value"):
			tag["value"] = frappe.utils.strip_html_tags(str(tag["value"]))


def create_meta(parent_name: str, tag_properties: dict):
	route_meta = frappe.new_doc("Website Route Meta")
	route_meta.update(
		{
			"__newname": parent_name,
		}
	)
	route_meta.append("meta_tags", tag_properties)
	route_meta.insert()


def create_meta_tag(tag_properties: dict):
	new_tag = frappe.new_doc("Website Meta Tag")
	new_tag.update(tag_properties)
	new_tag.insert()


def validate_meta_data_permissions(meta_type: str, route: str):
	roles = frappe.get_roles()

	if meta_type == "courses":
		if not ("Course Creator" in roles or "Moderator" in roles):
			frappe.throw(_("You do not have permission to update meta tags."))

	elif meta_type == "batches":
		if not ("Batch Evaluator" in roles or "Moderator" in roles or route in get_coordinator_batches()):
			frappe.throw(_("You do not have permission to update meta tags."))

	elif COORDINATOR_ROLE in roles and not {"Course Creator", "Batch Evaluator", "Moderator"} & set(roles):
		frappe.throw(_("You do not have permission to update meta tags."))


@frappe.whitelist()
def create_programming_exercise_submission(exercise: str, submission: str, code: str, test_cases: list):
	frappe.only_for(["Moderator", "Course Creator", "Batch Evaluator"])
	if submission == "new":
		return make_new_exercise_submission(exercise, code, test_cases)
	else:
		update_exercise_submission(submission, code, test_cases)


def make_new_exercise_submission(exercise: str, code: str, test_cases: list):
	submission = frappe.new_doc("LMS Programming Exercise Submission")
	submission.exercise = exercise
	submission.member = frappe.session.user
	submission.code = code

	for test_case in test_cases:
		submission.append(
			"test_cases",
			{
				"input": test_case.get("input"),
				"output": test_case.get("output"),
				"expected_output": test_case.get("expected_output"),
				"status": test_case.get("status", test_case.get("status", "Failed")),
			},
		)

	submission.status = get_exercise_status(test_cases)
	submission.insert()
	return submission.name


def update_exercise_submission(submission: str, code: str, test_cases: list):
	member = frappe.db.get_value("LMS Programming Exercise Submission", submission, "member")
	if member != frappe.session.user:
		frappe.throw(_("You do not have permission to update this submission."), frappe.PermissionError)

	update_test_cases(test_cases, submission)
	status = get_exercise_status(test_cases)
	frappe.db.set_value("LMS Programming Exercise Submission", submission, {"status": status, "code": code})


def get_exercise_status(test_cases: list):
	if not test_cases:
		return "Failed"

	if all(row.get("status", "Failed") == "Passed" for row in test_cases):
		return "Passed"
	else:
		return "Failed"


def update_test_cases(test_cases: list, submission: str):
	frappe.db.delete("LMS Test Case Submission", {"parent": submission})
	for row in test_cases:
		test_case = frappe.new_doc("LMS Test Case Submission")
		test_case.update(
			{
				"parent": submission,
				"parenttype": "LMS Programming Exercise Submission",
				"parentfield": "test_cases",
				"input": row.get("input"),
				"output": row.get("output"),
				"expected_output": row.get("expected_output"),
				"status": row.get("status", "Failed"),
			}
		)
		test_case.insert()


@frappe.whitelist()
def track_video_watch_duration(lesson: str, videos: list):
	"""
	Track the watch duration of videos in a lesson.
	"""
	if not isinstance(videos, list):
		videos = json.loads(videos)

	for video in videos:
		filters = {
			"lesson": lesson,
			"source": video.get("source"),
			"member": frappe.session.user,
		}
		existing_record = frappe.db.get_value(
			"LMS Video Watch Duration", filters, ["name", "watch_time"], as_dict=True
		)
		if existing_record and flt(existing_record.watch_time) < flt(video.get("watch_time")):
			frappe.db.set_value(
				"LMS Video Watch Duration",
				filters,
				"watch_time",
				video.get("watch_time"),
			)
		elif not existing_record:
			track_new_watch_time(lesson, video)


def track_new_watch_time(lesson: str, video: dict):
	doc = frappe.new_doc("LMS Video Watch Duration")
	doc.lesson = lesson
	doc.source = video.get("source")
	doc.watch_time = video.get("watch_time")
	doc.member = frappe.session.user
	doc.save()


@frappe.whitelist()
def get_course_progress_distribution(course: str, batch: str | None = None):
	if not can_view_course(course):
		frappe.throw(
			_("You do not have permission to access this course's progress data."), frappe.PermissionError
		)

	filters = {"course": course}
	member_filter = get_course_batch_member_filter(course, batch)
	if member_filter:
		filters["member"] = member_filter

	all_progress = frappe.get_all("LMS Enrollment", filters, pluck="progress")

	average_progress = get_average_course_progress(all_progress)
	progress_distribution = get_progress_distribution(all_progress)

	return {
		"average_progress": average_progress,
		"progress_distribution": progress_distribution,
		"enrolled": len(all_progress),
	}


def get_average_course_progress(progress_list: list):
	if not progress_list:
		return 0
	average_progress = sum(progress_list) / len(progress_list)
	return flt(average_progress, frappe.get_system_settings("float_precision") or 3)


# Progress bands shared by the dashboard filters and exports. They match the
# buckets of get_progress_distribution(): (low, high, high_inclusive).
PROGRESS_BANDS = {
	"just_started": (0, 30, False),
	"in_progress": (30, 60, False),
	"advanced": (60, 100, False),
	"completed": (100, 100, True),
}

STUDENT_SORTS = ("progress_desc", "progress_asc", "name_asc", "creation_desc", "creation_asc")


def get_progress_bounds(
	progress_band: str | None = None,
	min_progress: float | str | None = None,
	max_progress: float | str | None = None,
):
	"""(low, high, high_inclusive) for a band, or None when no range filter applies."""
	if not progress_band:
		return None
	if progress_band in PROGRESS_BANDS:
		return PROGRESS_BANDS[progress_band]
	if progress_band == "custom":
		low = flt(min_progress) if min_progress not in (None, "") else 0
		high = flt(max_progress) if max_progress not in (None, "") else 100
		if low > high:
			low, high = high, low
		return (low, high, True)
	frappe.throw(_("Invalid progress range."))


def progress_in_bounds(progress: float, bounds) -> bool:
	if not bounds:
		return True
	low, high, inclusive = bounds
	progress = flt(progress)
	return progress >= low and (progress <= high if inclusive else progress < high)


def sort_students(rows: list, sort: str | None) -> list:
	"""Sort student rows (dicts with member_name, progress, creation) in place."""
	sort = sort if sort in STUDENT_SORTS else "name_asc"
	by_name = lambda r: (r.get("member_name") or r.get("member") or "").lower()  # noqa: E731
	rows.sort(key=by_name)
	if sort == "progress_desc":
		rows.sort(key=lambda r: flt(r.get("progress")), reverse=True)
	elif sort == "progress_asc":
		rows.sort(key=lambda r: flt(r.get("progress")))
	elif sort == "creation_desc":
		rows.sort(key=lambda r: r.get("creation"), reverse=True)
	elif sort == "creation_asc":
		rows.sort(key=lambda r: r.get("creation"))
	return rows


# Course dashboard batch filter value meaning "students not in any batch of this course".
NO_BATCH = "__no_batch__"


def get_course_batches_with_members(course: str) -> dict:
	"""{batch: set(members)} for every batch that includes this course.

	Membership comes from LMS Batch Enrollment, not LMS Enrollment.enrollment_from_batch:
	that field is only set when the batch created the course enrollment, so students
	who were enrolled in the course before joining the batch would be missed."""
	BatchCourse = frappe.qb.DocType("Batch Course")
	BatchEnrollment = frappe.qb.DocType("LMS Batch Enrollment")
	batches = {
		b: set()
		for b in frappe.get_all(
			"Batch Course", {"course": course, "parenttype": "LMS Batch"}, pluck="parent"
		)
	}
	if not batches:
		return batches
	for row in (
		frappe.qb.from_(BatchEnrollment)
		.join(BatchCourse)
		.on(BatchCourse.parent == BatchEnrollment.batch)
		.select(BatchEnrollment.batch, BatchEnrollment.member)
		.where((BatchCourse.course == course) & (BatchCourse.parenttype == "LMS Batch"))
		.run(as_dict=True)
	):
		batches.setdefault(row.batch, set()).add(row.member)
	return batches


def get_course_batch_member_filter(course: str, batch: str | None):
	"""A frappe filter for LMS Enrollment.member limiting a course to one batch.

	None means no filter (all students). NO_BATCH keeps students who are in none of
	the batches that include this course."""
	if not batch:
		return None
	batches = get_course_batches_with_members(course)
	if batch == NO_BATCH:
		members = set().union(*batches.values()) if batches else set()
		return ["not in", list(members)] if members else None
	if batch not in batches:
		frappe.throw(_("This batch does not include this course."))
	# An impossible member keeps an empty batch from matching everyone
	return ["in", list(batches[batch]) or [""]]


@frappe.whitelist()
def get_course_batches(course: str) -> list:
	"""Batches that include this course, for the course dashboard batch filter."""
	if not can_view_course(course):
		frappe.throw(_("You are not authorized to view the batches of this course."), frappe.PermissionError)

	batches = get_course_batches_with_members(course)
	if not batches:
		return []
	rows = frappe.get_all(
		"LMS Batch",
		{"name": ["in", list(batches)]},
		["name", "title", "start_date"],
		order_by="start_date desc, creation desc",
	)
	for row in rows:
		row.students = len(batches.get(row.name, ()))
	return rows


@frappe.whitelist()
def get_course_students_progress(
	course: str,
	batch: str | None = None,
	search: str | None = None,
	progress_band: str | None = None,
	min_progress=None,
	max_progress=None,
	sort: str | None = "creation_desc",
	start: int = 0,
	page_length: int = 100,
):
	"""Paged, filterable, sortable list of a course's students, optionally for one batch."""
	if not can_view_course(course):
		frappe.throw(_("You are not authorized to view the progress of this course."), frappe.PermissionError)

	rows = get_filtered_course_students(
		course, search, progress_band, min_progress, max_progress, sort, batch
	)
	start = max(cint(start), 0)
	page_length = min(max(cint(page_length), 1), 1000)
	return {"students": rows[start : start + page_length], "total": len(rows)}


def get_filtered_course_students(
	course: str,
	search: str | None = None,
	progress_band: str | None = None,
	min_progress=None,
	max_progress=None,
	sort: str | None = None,
	batch: str | None = None,
) -> list:
	filters = {"course": course}
	if search:
		filters["member_name"] = ["like", f"%{search}%"]
	member_filter = get_course_batch_member_filter(course, batch)
	if member_filter:
		filters["member"] = member_filter
	rows = frappe.get_all(
		"LMS Enrollment",
		filters,
		["name", "member", "member_name", "member_image", "member_username", "progress", "creation"],
	)
	bounds = get_progress_bounds(progress_band, min_progress, max_progress)
	rows = [r for r in rows if progress_in_bounds(r.progress, bounds)]
	return sort_students(rows, sort)


def get_filtered_batch_students(
	batch: str,
	search: str | None = None,
	progress_band: str | None = None,
	min_progress=None,
	max_progress=None,
	sort: str | None = None,
) -> list:
	"""Batch students with their batch progress: the average course progress
	across the batch's courses (a course they aren't enrolled in counts as 0)."""
	filters = {"batch": batch}
	if search:
		filters["member_name"] = ["like", f"%{search}%"]
	students = frappe.get_all(
		"LMS Batch Enrollment",
		filters,
		["name", "member", "member_name", "member_username", "member_image", "creation"],
	)
	courses = frappe.get_all("Batch Course", {"parent": batch}, pluck="course")
	per_member = {}
	if courses and students:
		for row in frappe.get_all(
			"LMS Enrollment",
			{"course": ["in", courses], "member": ["in", [s.member for s in students]]},
			["member", "progress"],
		):
			per_member.setdefault(row.member, []).append(flt(row.progress))
	for student in students:
		values = per_member.get(student.member, [])
		student.progress = round(sum(values) / len(courses), 2) if courses else 0

	bounds = get_progress_bounds(progress_band, min_progress, max_progress)
	students = [s for s in students if progress_in_bounds(s.progress, bounds)]
	return sort_students(students, sort)


@frappe.whitelist()
def get_batch_students_progress(
	batch: str,
	search: str | None = None,
	progress_band: str | None = None,
	min_progress=None,
	max_progress=None,
	sort: str | None = "creation_desc",
	start: int = 0,
	page_length: int = 50,
):
	"""Paged, filterable, sortable list of a batch's students with batch progress."""
	if not can_manage_batch(batch):
		frappe.throw(_("You are not authorized to view the progress of this batch."), frappe.PermissionError)

	rows = get_filtered_batch_students(batch, search, progress_band, min_progress, max_progress, sort)
	start = max(cint(start), 0)
	page_length = min(max(cint(page_length), 1), 500)
	return {"students": rows[start : start + page_length], "total": len(rows)}


LAGGING_PROGRESS_THRESHOLD = 30
MAX_BATCH_MESSAGE_RECIPIENTS = 200


@frappe.whitelist()
def get_lagging_students(batch: str, threshold: float | None = None):
	"""Students of a batch whose batch progress is below the threshold (default 30%)."""
	if not can_manage_batch(batch):
		frappe.throw(_("You are not authorized to view the progress of this batch."), frappe.PermissionError)

	threshold = flt(threshold) if threshold not in (None, "") else LAGGING_PROGRESS_THRESHOLD
	students = get_filtered_batch_students(batch, sort="progress_asc")
	return [s for s in students if flt(s.progress) < threshold]


@frappe.whitelist()
def send_batch_student_message(
	batch: str,
	students: list | str,
	subject: str,
	message: str,
	send_email: bool = True,
	send_notification: bool = True,
):
	"""Send an individual email / in-app notification to selected students of a batch.

	Not an announcement: it is not stored as a Communication on the batch and each
	student only sees their own copy. `{{ student_name }}`, `{{ batch }}` and
	`{{ progress }}` placeholders in subject/message are filled in per student."""
	if not can_manage_batch(batch):
		frappe.throw(_("You are not authorized to message students of this batch."), frappe.PermissionError)

	students = frappe.parse_json(students) if isinstance(students, str) else students
	students = list(dict.fromkeys(students or []))
	send_email, send_notification = cint(send_email), cint(send_notification)

	if not students:
		frappe.throw(_("Select at least one student."))
	if len(students) > MAX_BATCH_MESSAGE_RECIPIENTS:
		frappe.throw(_("You can message at most {0} students at a time.").format(MAX_BATCH_MESSAGE_RECIPIENTS))
	if not (subject or "").strip() or not (message or "").strip():
		frappe.throw(_("Subject and message are required."))
	if not (send_email or send_notification):
		frappe.throw(_("Choose at least one of email or notification."))

	enrolled = {
		s.member: s
		for s in get_filtered_batch_students(batch)
		if s.member in students
	}
	invalid = [s for s in students if s not in enrolled]
	if invalid:
		frappe.throw(_("These users are not enrolled in this batch: {0}").format(", ".join(invalid)))

	batch_title = frappe.db.get_value("LMS Batch", batch, "title")
	sender_name, sender_email = frappe.db.get_value("User", frappe.session.user, ["full_name", "email"])

	batch_courses = frappe.get_all("Batch Course", {"parent": batch}, ["course", "title"], order_by="idx")
	course_progress = {
		(row.member, row.course): flt(row.progress)
		for row in frappe.get_all(
			"LMS Enrollment",
			{"course": ["in", [c.course for c in batch_courses]], "member": ["in", students]},
			["member", "course", "progress"],
		)
	}

	def fill(text, student):
		course_titles = [c.title or c.course for c in batch_courses]
		pending = [
			c.title or c.course
			for c in batch_courses
			if course_progress.get((student.member, c.course), 0) < 100
		]
		values = {
			"student_name": student.member_name or student.member,
			"batch": batch_title,
			"progress": f"{flt(student.progress):g}%",
			"courses": ", ".join(course_titles),
			"pending_courses": ", ".join(pending),
		}
		for key, value in values.items():
			text = re.sub(r"\{\{\s*" + key + r"\s*\}\}", str(value), text)
		return text

	for member in students:
		student = enrolled[member]
		student_subject = fill(subject, student)
		student_message = fill(message, student)

		emailed = 0
		if send_email:
			queued = frappe.sendmail(
				recipients=[member],
				subject=student_subject,
				template="batch_student_message",
				args={
					"message": student_message,
					"sender_name": sender_name,
					"batch_title": batch_title,
				},
				reply_to=sender_email,
				header=[_(batch_title), "green"],
				retry=3,
			)
			emailed = 1 if queued else 0

		if send_notification:
			make_notification_logs(
				frappe._dict(
					{
						"subject": student_subject,
						"email_content": student_message,
						"document_type": "LMS Batch",
						"document_name": batch,
						"from_user": frappe.session.user,
						"type": "Alert",
						"link": get_lms_route(f"batches/{batch}"),
					}
				),
				[member],
			)

		frappe.get_doc(
			{
				"doctype": "LMS Batch Message Log",
				"batch": batch,
				"sender": frappe.session.user,
				"recipient": member,
				"subject": student_subject,
				"message": student_message,
				"sent_email": emailed,
				"sent_notification": send_notification,
			}
		).insert(ignore_permissions=True)

	return {"sent": len(students)}


@frappe.whitelist()
def get_auto_mail_recipients(rule: str):
	"""Who a saved auto mail rule matches right now: total count and a short sample."""
	frappe.only_for("System Manager")
	from lms.lms.auto_mail import get_matching_students

	doc = frappe.get_doc("LMS Auto Mail Rule", rule)
	rows = get_matching_students(doc)
	return {
		"count": len(rows),
		"sample": [
			{"member": r.member, "member_name": r.member_name, "course": r.course_title, "progress": r.progress}
			for r in rows[:10]
		],
	}


@frappe.whitelist()
def send_auto_mail_test(rule: str):
	"""Send the rule's drafted mail to the current user, using sample student details."""
	frappe.only_for("System Manager")
	from lms.lms.auto_mail import has_outgoing_email, render_mail

	if not has_outgoing_email():
		frappe.throw(_("Please setup a default outgoing Email Account first."))

	doc = frappe.get_doc("LMS Auto Mail Rule", rule)
	sample = frappe._dict(
		member=frappe.session.user,
		member_name=frappe.db.get_value("User", frappe.session.user, "full_name"),
		course_title=frappe.db.get_value("LMS Course", doc.course, "title") if doc.course else _("Sample Course"),
		progress=doc.progress_percent,
	)
	mail = render_mail(doc, sample)
	frappe.sendmail(
		recipients=[frappe.session.user],
		subject=_("[Test] {0}").format(mail.get("subject")),
		content=mail.get("message"),
		header=[_("Progress Reminder"), "orange"],
	)
	return {"sent_to": frappe.session.user}


def get_progress_distribution(progressList: list):
	distribution = [
		{
			"name": "Just Started (0-30%)",
			"value": len([p for p in progressList if 0 <= p < 30]),
		},
		{
			"name": "In Progress (30-60%)",
			"value": len([p for p in progressList if 30 <= p < 60]),
		},
		{
			"name": "Advanced (60-99%)",
			"value": len([p for p in progressList if 60 <= p < 100]),
		},
		{
			"name": "Completed (100%)",
			"value": len([p for p in progressList if p == 100]),
		},
	]

	return distribution


@frappe.whitelist(allow_guest=True)
def get_pwa_manifest():
	title = frappe.db.get_single_value("Website Settings", "app_name") or "Frappe Learning"
	banner_image = frappe.db.get_single_value("Website Settings", "banner_image")

	manifest = {
		"name": title,
		"short_name": title,
		"description": "Easy to use, 100% open source Learning Management System",
		"start_url": get_lms_route(),
		"icons": [
			{
				"src": banner_image or "/assets/lms/frontend/manifest/manifest-icon-192.maskable.png",
				"sizes": "192x192",
				"type": "image/png",
				"purpose": "maskable any",
			}
		],
	}

	return Response(json.dumps(manifest), status=200, content_type="application/manifest+json")


@frappe.whitelist()
def get_profile_details(username: str):
	details = frappe.db.get_value(
		"User",
		{"username": username},
		[
			"first_name",
			"last_name",
			"full_name",
			"name",
			"username",
			"user_image",
			"bio",
			"headline",
			"language",
			"cover_image",
			"open_to",
			"linkedin",
			"github",
			"twitter",
		],
		as_dict=True,
	)
	roles = frappe.get_roles(details.name)
	if not has_lms_role():
		frappe.throw(
			_("User does not have permission to access this user's profile details."), frappe.PermissionError
		)
	details.roles = roles
	return details


@frappe.whitelist()
def get_streak_info():
	all_dates = fetch_activity_dates(frappe.session.user)
	streak, longest_streak = calculate_streaks(all_dates)
	current_streak = calculate_current_streak(all_dates, streak)

	return {
		"current_streak": current_streak,
		"longest_streak": longest_streak,
	}


def fetch_activity_dates(user: str):
	doctypes = [
		"LMS Course Progress",
		"LMS Quiz Submission",
		"LMS Assignment Submission",
		"LMS Programming Exercise Submission",
	]

	all_dates = []
	for dt in doctypes:
		all_dates.extend(frappe.get_all(dt, {"member": user}, pluck="creation"))

	return sorted({d.date() if hasattr(d, "date") else d for d in all_dates})


def calculate_streaks(all_dates: list):
	streak = 0
	longest_streak = 0
	prev_day = None

	for d in all_dates:
		if d.weekday() in (5, 6):
			continue

		if prev_day:
			expected = prev_day + timedelta(days=1)
			while expected.weekday() in (5, 6):
				expected += timedelta(days=1)

			streak = streak + 1 if d == expected else 1
		else:
			streak = 1

		longest_streak = max(longest_streak, streak)
		prev_day = d

	return streak, longest_streak


def calculate_current_streak(all_dates: list, streak: int):
	if not all_dates:
		return 0

	last_date = all_dates[-1]
	today = getdate()

	ref_day = today
	while ref_day.weekday() in (5, 6):
		ref_day -= timedelta(days=1)

	if last_date == ref_day or last_date == ref_day - timedelta(days=1):
		return streak
	return 0


@frappe.whitelist()
def get_my_live_classes():
	my_live_classes = []

	batches = frappe.get_all(
		"LMS Batch Enrollment",
		{
			"member": frappe.session.user,
		},
		order_by="creation desc",
		pluck="batch",
	)

	live_class_details = frappe.get_all(
		"LMS Live Class",
		filters={
			"date": [">=", getdate()],
			"batch_name": ["in", batches],
		},
		fields=[
			"name",
			"title",
			"description",
			"time",
			"date",
			"duration",
			"attendees",
			"start_url",
			"join_url",
			"owner",
		],
		limit=2,
		order_by="date",
	)

	if len(live_class_details):
		for live_class in live_class_details:
			live_class.course_title = frappe.db.get_value("LMS Course", live_class.course, "title")

			my_live_classes.append(live_class)

	return my_live_classes


@frappe.whitelist()
def get_created_courses():
	created_courses = []
	roles = frappe.get_roles()

	CourseInstructor = frappe.qb.DocType("Course Instructor")
	Course = frappe.qb.DocType("LMS Course")

	base_query = (
		frappe.qb.from_(CourseInstructor)
		.join(Course)
		.on(CourseInstructor.parent == Course.name)
		.select(Course.name)
		.distinct()
		.orderby(Course.published_on, order=frappe.qb.desc)
		.limit(3)
	)

	query = base_query.where(CourseInstructor.instructor == frappe.session.user)
	results = query.run(as_dict=True)
	for course in get_coordinator_courses():
		if len(results) < 3 and not any(row["name"] == course for row in results):
			results.append({"name": course})

	if not len(results) and ("Moderator" in roles):
		results = base_query.run(as_dict=True)

	courses = [row["name"] for row in results]
	for course in courses:
		course_details = get_course_details(course)
		created_courses.append(course_details)

	return created_courses


def get_staff_batches() -> list:
	"""Batches the current user teaches or coordinates."""
	taught = frappe.get_all(
		"Course Instructor",
		{"instructor": frappe.session.user, "parenttype": "LMS Batch"},
		pluck="parent",
	)
	return list(set(taught + get_coordinator_batches()))


@frappe.whitelist()
def get_created_batches():
	created_batches = []

	batches = frappe.get_all(
		"LMS Batch",
		{"name": ["in", get_staff_batches()], "start_date": [">=", getdate()]},
		pluck="name",
		order_by="start_date asc",
		limit=4,
	)

	for batch in batches:
		batch_details = get_batch_details(batch)
		created_batches.append(batch_details)

	return created_batches


@frappe.whitelist()
def get_admin_live_classes():
	return frappe.get_all(
		"LMS Live Class",
		{"batch_name": ["in", get_staff_batches()], "date": [">=", getdate()]},
		[
			"name",
			"title",
			"description",
			"time",
			"date",
			"duration",
			"attendees",
			"start_url",
			"join_url",
			"owner",
		],
		order_by="date asc",
		limit=4,
	)


@frappe.whitelist()
def get_admin_evals():
	evals = frappe.get_all(
		"LMS Certificate Request",
		{
			"evaluator": frappe.session.user,
			"date": [">=", getdate()],
			"status": "Upcoming",
		},
		[
			"name",
			"date",
			"start_time",
			"course",
			"evaluator",
			"google_meet_link",
			"member",
			"member_name",
		],
		limit=4,
		order_by="date asc",
	)

	for evaluation in evals:
		evaluation.course_title = frappe.db.get_value("LMS Course", evaluation.course, "title")

	return evals


@frappe.whitelist()
def get_my_courses():
	my_courses = []
	courses = get_my_latest_courses()

	if not len(courses):
		courses = get_featured_home_courses()

	if not len(courses):
		courses = get_popular_courses()

	for course in courses:
		my_courses.append(get_course_details(course))

	return my_courses


def get_my_latest_courses():
	return frappe.get_all(
		"LMS Enrollment",
		{
			"member": frappe.session.user,
		},
		order_by="modified desc",
		limit=3,
		pluck="course",
	)


def get_featured_home_courses():
	return frappe.get_all(
		"LMS Course",
		{"published": 1, "featured": 1},
		order_by="published_on desc",
		limit=3,
		pluck="name",
	)


def get_popular_courses():
	return frappe.get_all(
		"LMS Course",
		{
			"published": 1,
		},
		order_by="enrollments desc",
		limit=3,
		pluck="name",
	)


@frappe.whitelist()
def get_my_batches():
	my_batches = []
	batches = get_my_latest_batches()

	if not len(batches):
		batches = get_upcoming_batches()

	for batch in batches:
		batch_details = get_batch_details(batch)
		if batch_details:
			my_batches.append(batch_details)

	return my_batches


def get_my_latest_batches():
	return frappe.get_all(
		"LMS Batch Enrollment",
		{
			"member": frappe.session.user,
		},
		order_by="creation desc",
		limit=4,
		pluck="batch",
	)


def get_upcoming_batches():
	return frappe.get_all(
		"LMS Batch",
		{
			"published": 1,
			"start_date": [">=", getdate()],
		},
		order_by="start_date asc",
		limit=4,
		pluck="name",
	)


@frappe.whitelist()
def delete_programming_exercise(exercise: str):
	frappe.only_for(["Moderator", "Course Creator", "Batch Evaluator"])
	frappe.db.delete("LMS Programming Exercise Submission", {"exercise": exercise})
	frappe.db.delete("LMS Programming Exercise", exercise)


@frappe.whitelist()
def get_lesson_completion_stats(course: str, batch: str | None = None):
	roles = frappe.get_roles()
	if "Course Creator" not in roles and "Moderator" not in roles and not can_view_course(course):
		frappe.throw(_("You do not have permission to access lesson completion stats."))

	CourseProgress = frappe.qb.DocType("LMS Course Progress")
	LessonReference = frappe.qb.DocType("Lesson Reference")
	ChapterReference = frappe.qb.DocType("Chapter Reference")
	Lesson = frappe.qb.DocType("Course Lesson")

	progress_join = (
		(CourseProgress.lesson == LessonReference.lesson)
		& (CourseProgress.course == course)
		& (CourseProgress.status == "Complete")
	)
	member_filter = get_course_batch_member_filter(course, batch)
	if member_filter:
		operator, members = member_filter
		progress_join &= (
			CourseProgress.member.isin(members) if operator == "in" else CourseProgress.member.notin(members)
		)

	rows = (
		frappe.qb.from_(LessonReference)
		.join(ChapterReference)
		.on(LessonReference.parent == ChapterReference.chapter)
		.join(Lesson)
		.on(LessonReference.lesson == Lesson.name)
		.left_join(CourseProgress)
		.on(progress_join)
		.select(
			LessonReference.idx,
			ChapterReference.idx.as_("chapter_idx"),
			CourseProgress.lesson,
			Lesson.title,
			Lesson.name.as_("lesson_name"),
			fn.Count(CourseProgress.name).as_("completion_count"),
		)
		.where(ChapterReference.parent == course)
		.groupby(LessonReference.lesson)
		.orderby(ChapterReference.idx, LessonReference.idx)
		.run(as_dict=True)
	)

	return rows


def can_manage_member_progress(course: str) -> bool:
	return bool(has_moderator_role() or has_evaluator_role() or can_modify_course(course))


def get_course_lessons_in_order(course: str) -> list:
	LessonReference = frappe.qb.DocType("Lesson Reference")
	ChapterReference = frappe.qb.DocType("Chapter Reference")
	Lesson = frappe.qb.DocType("Course Lesson")

	return (
		frappe.qb.from_(LessonReference)
		.join(ChapterReference)
		.on(LessonReference.parent == ChapterReference.chapter)
		.join(Lesson)
		.on(LessonReference.lesson == Lesson.name)
		.select(
			Lesson.name.as_("lesson"),
			Lesson.title,
			ChapterReference.idx.as_("chapter_idx"),
			LessonReference.idx,
		)
		.where(ChapterReference.parent == course)
		.orderby(ChapterReference.idx, LessonReference.idx)
		.run(as_dict=True)
	)


@frappe.whitelist()
def get_member_lesson_progress(course: str, member: str):
	if not can_manage_member_progress(course):
		frappe.throw(_("You do not have permission to view this student's progress."), frappe.PermissionError)

	completed = set(
		frappe.get_all(
			"LMS Course Progress",
			{"course": course, "member": member, "status": "Complete"},
			pluck="lesson",
		)
	)
	lessons = get_course_lessons_in_order(course)
	for lesson in lessons:
		lesson.status = "Complete" if lesson.lesson in completed else "Pending"
	return lessons


@frappe.whitelist()
def set_member_lesson_progress(course: str, member: str, lessons: list, complete: bool = True):
	"""Mark lessons complete (or clear their progress) on behalf of a student,
	e.g. a late joiner who already attended those lectures in the live classroom."""
	if not can_manage_member_progress(course):
		frappe.throw(_("You do not have permission to update this student's progress."), frappe.PermissionError)

	if isinstance(lessons, str):
		lessons = json.loads(lessons)
	complete = cint(complete)

	if not frappe.db.exists("LMS Enrollment", {"course": course, "member": member}):
		frappe.throw(_("Student is not enrolled in this course."))

	course_lessons = {row.lesson for row in get_course_lessons_in_order(course)}
	invalid = [lesson for lesson in lessons if lesson not in course_lessons]
	if invalid:
		frappe.throw(_("Lessons {0} do not belong to this course.").format(", ".join(invalid)))

	for lesson in lessons:
		existing = frappe.db.get_value(
			"LMS Course Progress", {"lesson": lesson, "member": member}, ["name", "status"], as_dict=True
		)
		# Doc methods (not db.set_value) so on_update/after_delete recalculate course progress.
		if complete:
			if not existing:
				frappe.get_doc(
					{
						"doctype": "LMS Course Progress",
						"lesson": lesson,
						"member": member,
						"status": "Complete",
					}
				).insert(ignore_permissions=True)
			elif existing.status != "Complete":
				doc = frappe.get_doc("LMS Course Progress", existing.name)
				doc.status = "Complete"
				doc.save(ignore_permissions=True)
		elif existing:
			frappe.delete_doc("LMS Course Progress", existing.name, ignore_permissions=True)

	return frappe.db.get_value("LMS Enrollment", {"course": course, "member": member}, "progress")


@frappe.whitelist()
def get_course_assessment_progress(course: str, member: str, batch: str | None = None):
	# Batch staff may look at a course of their batch for a student of that batch.
	batch_access = bool(
		batch
		and can_manage_batch(batch)
		and frappe.db.exists("Batch Course", {"parent": batch, "course": course})
		and frappe.db.exists("LMS Batch Enrollment", {"batch": batch, "member": member})
	)
	if not batch_access and not can_view_course(course):
		frappe.throw(
			_("You do not have permission to access this course's assessment data."), frappe.PermissionError
		)

	quizzes = get_course_quiz_progress(course, member)
	assignments = get_course_assignment_progress(course, member)
	programming_exercises = get_course_programming_exercise_progress(course, member)

	return {
		"quizzes": quizzes,
		"assignments": assignments,
		"exercises": programming_exercises,
	}


def get_course_quiz_progress(course: str, member: str):
	quizzes = get_assessment_from_lesson(course, "quiz")
	attempts = []

	for quiz in quizzes:
		submissions = frappe.get_all(
			"LMS Quiz Submission",
			{
				"quiz": quiz.name,
				"member": member,
			},
			["name", "score", "percentage", "quiz", "quiz_title"],
			order_by="creation desc",
			limit=1,
		)
		if len(submissions):
			attempt = submissions[0]
		else:
			attempt = frappe._dict(
				{
					"quiz": quiz.name,
					"quiz_title": frappe.db.get_value("LMS Quiz", quiz.name, "title"),
					"score": 0,
					"percentage": 0,
				}
			)

		attempt.update({"chapter_idx": quiz.chapter_idx, "idx": quiz.idx})
		attempts.append(attempt)

	details = get_quiz_question_attempts([member], [q.name for q in quizzes])
	for attempt in attempts:
		info = details[(member, attempt.quiz)]
		attempt.total_attempts = info.total_attempts
		attempt.questions = info.questions

	return attempts


def get_quiz_questions(quizzes: list) -> dict:
	"""{quiz: [{question, type, text}]} in the quiz's own question order."""
	if not quizzes:
		return {}
	rows = frappe.get_all(
		"LMS Quiz Question",
		{"parent": ["in", list(quizzes)], "parenttype": "LMS Quiz"},
		["parent", "question", "type", "idx"],
		order_by="parent, idx",
	)
	texts = {}
	names = list({r.question for r in rows if r.question})
	if names:
		for q in frappe.get_all("LMS Question", {"name": ["in", names]}, ["name", "question", "type"]):
			texts[q.name] = q
	out = {}
	for r in rows:
		q = texts.get(r.question) or frappe._dict()
		out.setdefault(r.parent, []).append(
			frappe._dict(
				question=r.question,
				type=r.type or q.get("type"),
				text=strip_html_tags(q.get("question") or r.question or "").strip(),
			)
		)
	return out


def get_quiz_question_attempts(members: list, quizzes: list) -> dict:
	"""Per-question attempt history, keyed by (member, quiz).

	Each quiz submission is one attempt. For every question we count the
	attempts in which that question actually appeared (shuffled / limited
	question sets can leave it out) up to and including the first correct one.
	"""
	result = {}
	if not members or not quizzes:
		return result

	Submission = frappe.qb.DocType("LMS Quiz Submission")
	Result = frappe.qb.DocType("LMS Quiz Result")
	rows = (
		frappe.qb.from_(Submission)
		.left_join(Result)
		.on((Result.parent == Submission.name) & (Result.parenttype == "LMS Quiz Submission"))
		.select(
			Submission.name.as_("submission"),
			Submission.member,
			Submission.quiz,
			Submission.creation,
			Result.question_name,
			Result.is_correct,
		)
		.where(Submission.member.isin(list(members)) & Submission.quiz.isin(list(quizzes)))
		.orderby(Submission.creation)
	).run(as_dict=True)

	questions_by_quiz = get_quiz_questions(quizzes)
	history = {}
	for row in rows:
		key = (row.member, row.quiz)
		entry = history.setdefault(key, {"submissions": set(), "per_question": {}})
		entry["submissions"].add(row.submission)
		if not row.question_name:
			continue
		q = entry["per_question"].setdefault(
			row.question_name, {"tries": 0, "attempts_to_correct": None, "first_correct_on": None}
		)
		if q["attempts_to_correct"] is not None:
			continue  # already answered correctly; later attempts don't matter
		q["tries"] += 1
		if cint(row.is_correct):
			q["attempts_to_correct"] = q["tries"]
			q["first_correct_on"] = row.creation

	empty = {"submissions": set(), "per_question": {}}
	for member in members:
		for quiz in quizzes:
			result[(member, quiz)] = _quiz_attempt_summary(
				history.get((member, quiz), empty), questions_by_quiz.get(quiz, [])
			)
	return result


def _quiz_attempt_summary(entry: dict, quiz_questions: list):
	"""Per-question attempt summary for one student's submissions of one quiz."""
	questions = []
	for number, question in enumerate(quiz_questions, start=1):
		stats = entry["per_question"].get(question.question) or {}
		tries = stats.get("tries", 0)
		if question.type == "Open Ended":
			state = "manual"
		elif stats.get("attempts_to_correct"):
			state = "correct"
		elif tries:
			state = "not_correct"
		else:
			state = "not_attempted"
		questions.append(
			frappe._dict(
				number=number,
				question=question.question,
				text=question.text,
				type=question.type,
				state=state,
				tries=tries,
				attempts_to_correct=stats.get("attempts_to_correct"),
				first_correct_on=stats.get("first_correct_on"),
				label=quiz_attempt_label(state, stats.get("attempts_to_correct"), tries),
			)
		)
	return frappe._dict(total_attempts=len(entry["submissions"]), questions=questions)


def quiz_attempt_label(state: str, attempts_to_correct: int | None, tries: int) -> str:
	if state == "correct":
		return _("Correct on attempt {0}").format(attempts_to_correct)
	if state == "not_correct":
		if tries == 1:
			return _("Not yet correct (1 try)")
		return _("Not yet correct ({0} tries)").format(tries)
	if state == "manual":
		return _("Manually graded")
	return _("Not attempted")


def get_course_assignment_progress(course: str, member: str):
	assignments = get_assessment_from_lesson(course, "assignment")
	submissions = []

	for assignment in assignments:
		assignment_subs = frappe.get_all(
			"LMS Assignment Submission",
			{
				"assignment": assignment.name,
				"member": member,
			},
			["name", "status", "assignment", "assignment_title", "creation", "last_uploaded_on"],
			order_by="creation desc",
			limit=1,
		)
		if len(assignment_subs):
			submission = assignment_subs[0]
		else:
			submission = frappe._dict(
				{
					"assignment": assignment.name,
					"assignment_title": frappe.db.get_value("LMS Assignment", assignment.name, "title"),
					"status": "Not Submitted",
				}
			)

		submission.update({"chapter_idx": assignment.chapter_idx, "idx": assignment.idx})
		submissions.append(submission)

	return submissions


def get_course_programming_exercise_progress(course: str, member: str):
	exercises = get_assessment_from_lesson(course, "program")
	submissions = []

	for exercise in exercises:
		exercise_subs = frappe.get_all(
			"LMS Programming Exercise Submission",
			{
				"exercise": exercise.name,
				"member": member,
			},
			["name", "status", "exercise", "exercise_title"],
			order_by="creation desc",
			limit=1,
		)
		if len(exercise_subs):
			submission = exercise_subs[0]
		else:
			submission = frappe._dict(
				{
					"exercise": exercise.name,
					"exercise_title": frappe.db.get_value(
						"LMS Programming Exercise", exercise.name, "title"
					),
					"status": "Not Attempted",
				}
			)

		submission.update({"chapter_idx": exercise.chapter_idx, "idx": exercise.idx})
		submissions.append(submission)

	return submissions


def get_assessment_from_lesson(course: str, assessment_type: str):
	"""Assessments embedded in a course's lessons, in outline order.

	"Course Lesson" sorts by `modified desc`, so listing the lessons with a
	plain get_all walked them in last-edited order and the assessment panels
	came out shuffled (2.1, then 9.2, then 5.1). Walk the outline instead —
	chapter position, then lesson position — so the panels read top to bottom
	like the course does, and line up with the Lesson Progress list beside
	them, which is already ordered this way.

	Each entry also carries the position of the lesson it sits in
	(`chapter_idx`, `idx`), so a progress row can be labelled "2.1" like the
	lessons are and the sequence is visible rather than merely implied.
	"""
	ChapterReference = frappe.qb.DocType("Chapter Reference")
	LessonReference = frappe.qb.DocType("Lesson Reference")
	Lesson = frappe.qb.DocType("Course Lesson")

	assessments = []
	lessons = (
		frappe.qb.from_(LessonReference)
		.join(ChapterReference)
		.on(LessonReference.parent == ChapterReference.chapter)
		.join(Lesson)
		.on(LessonReference.lesson == Lesson.name)
		.select(
			Lesson.name,
			Lesson.title,
			Lesson.content,
			LessonReference.idx,
			ChapterReference.idx.as_("chapter_idx"),
		)
		.where(ChapterReference.parent == course)
		.orderby(ChapterReference.idx, LessonReference.idx)
		.run(as_dict=True)
	)

	for lesson in lessons:
		if lesson.content:
			content = json.loads(lesson.content)
			for block in content.get("blocks", []):
				if block.get("type") == assessment_type:
					data_field = "exercise" if assessment_type == "program" else assessment_type
					assessment_name = block.get("data", {}).get(data_field)
					if not assessment_name:
						continue
					assessments.append(
						frappe._dict(
							{
								"name": assessment_name,
								"chapter_idx": lesson.chapter_idx,
								"idx": lesson.idx,
							}
						)
					)

	return assessments


@frappe.whitelist()
def get_badges(member: str):
	if not has_lms_role():
		frappe.throw(_("You do not have permission to access badges."), frappe.PermissionError)

	badges = frappe.get_all(
		"LMS Badge Assignment",
		{"member": member},
		["name", "member", "badge", "badge_image", "badge_description", "issued_on"],
	)

	return badges


@frappe.whitelist()
def clear_demo_data():
	frappe.only_for("Moderator")
	quiz_title = "Do you know Frappe Learning?"
	if frappe.db.exists("LMS Quiz", {"title": quiz_title}):
		frappe.db.delete("LMS Quiz", {"title": quiz_title})

	demo_course = frappe.get_all("LMS Course", {"title": "A guide to Frappe Learning"}, pluck="name")

	if len(demo_course):
		delete_course(demo_course[0])

	users = ["ash@ipp.com", "john.doe@example.com", "jane.smith@example.com", "jannat@example.com"]
	for user in users:
		if frappe.db.exists("User", user):
			frappe.delete_doc("User", user, ignore_permissions=True)

	frappe.db.set_single_value("LMS Settings", "demo_data_present", False)


@frappe.whitelist()
def search_users_by_role(
	txt: str = "",
	roles: str | list | None = None,
	page_length: int = 10,
	names: str | list | None = None,
):
	"""Returns users with `roles` in search_link format. `names` skips the txt match and returns those users directly."""
	frappe.only_for(["Moderator", "Course Creator", "Batch Evaluator", COORDINATOR_ROLE])
	if not roles:
		return []

	if isinstance(roles, str):
		roles = json.loads(roles)

	if isinstance(names, str):
		names = json.loads(names)

	invalid_roles = set(roles) - set(LMS_ROLES)
	if invalid_roles:
		frappe.throw(_("Cannot search for roles: {0}").format(", ".join(invalid_roles)))

	users_with_roles = frappe.get_all(
		"Has Role",
		filters={"role": ["in", roles], "parenttype": "User"},
		pluck="parent",
		distinct=True,
	)

	if not users_with_roles:
		return []

	filters = [
		["name", "in", users_with_roles],
		["name", "not in", ["Administrator", "Guest"]],
		["enabled", "=", 1],
	]
	or_filters = None
	limit = cint(page_length)
	if names:
		filters.append(["name", "in", names])
		limit = len(names)
	else:
		or_filters = [
			["full_name", "like", f"%{txt}%"],
			["name", "like", f"%{txt}%"],
		]

	results = frappe.get_all(
		"User",
		filters=filters,
		or_filters=or_filters,
		fields=["name", "full_name", "user_image"],
		limit_page_length=limit,
		order_by="full_name asc",
	)

	return [
		{
			"value": r.name,
			"description": r.full_name or r.name,
			"label": r.full_name or r.name,
			"user_image": r.user_image,
		}
		for r in results
	]


@frappe.whitelist()
def get_instructor_options(txt: str = "", page_length: int = 20):
	"""Return enabled instructors for the chapter-level (session) instructor selector.

	Faculty teaching a session hold the Evaluator (Batch Evaluator) role; requiring
	Course Creator on top of it kept them out of this dropdown, so Evaluator is
	accepted here until the Roles and Rights exercise settles the role model.
	Course Creator and Moderator stay listed so nobody who teaches today drops off.
	Students and other non-teaching users still never appear.
	"""
	if not (has_moderator_role() or has_course_instructor_role() or has_evaluator_role()):
		frappe.throw(_("You are not authorized to view instructor options."), frappe.PermissionError)

	instructor_roles = ["Batch Evaluator", "Course Creator", "Moderator"]
	instructor_users = frappe.get_all(
		"Has Role",
		filters={"parenttype": "User", "role": ["in", instructor_roles]},
		pluck="parent",
		distinct=True,
	)
	if not instructor_users:
		return []

	filters = [
		["enabled", "=", 1],
		["name", "in", instructor_users],
		["name", "not in", ["Administrator", "Guest"]],
	]
	if txt:
		filters.append(["full_name", "like", f"%{txt}%"])

	results = frappe.get_all(
		"User",
		filters=filters,
		fields=["name", "full_name", "user_image"],
		page_length=cint(page_length),
		order_by="full_name asc",
		ignore_permissions=True,
	)

	return [
		{
			"value": r.name,
			"label": r.full_name or r.name,
			"description": r.name,
			"user_image": r.user_image,
		}
		for r in results
	]

@frappe.whitelist()
def export_course_as_zip(course_name: str):
	if not can_modify_course(course_name):
		frappe.throw(_("You do not have permission to export this course."), frappe.PermissionError)

	export_course_zip(course_name)


@frappe.whitelist()
def download_my_course_notes(course: str):
	"""Download the logged-in learner's notes and highlights for a course as a PDF.

	Notes are looked up by lesson (not the note's `course` field, which older
	and current note writes leave empty) and ordered by chapter, then lesson.
	"""
	from frappe.utils.pdf import get_pdf

	if frappe.session.user == "Guest":
		frappe.throw(_("Please log in to download your notes."), frappe.PermissionError)

	course_title = frappe.db.get_value("LMS Course", course, "title")
	if not course_title:
		frappe.throw(_("Course not found."), frappe.DoesNotExistError)

	chapters = frappe.get_all("Chapter Reference", {"parent": course}, order_by="idx", pluck="chapter")
	sections = []
	for chapter in chapters:
		lessons = frappe.get_all("Lesson Reference", {"parent": chapter}, order_by="idx", pluck="lesson")
		if not lessons:
			continue
		notes = frappe.get_all(
			"LMS Lesson Note",
			{"member": frappe.session.user, "lesson": ("in", lessons)},
			["lesson", "note", "highlighted_text"],
			order_by="creation asc",
		)
		by_lesson = {}
		for note in notes:
			by_lesson.setdefault(note.lesson, []).append(note)

		lesson_blocks = []
		for lesson in lessons:
			rows = by_lesson.get(lesson)
			if not rows:
				continue
			plain = [r.note for r in rows if not r.highlighted_text and is_note_filled(r.note)]
			highlights = [r for r in rows if r.highlighted_text]
			if not plain and not highlights:
				continue
			lesson_blocks.append(
				{
					"title": frappe.db.get_value("Course Lesson", lesson, "title") or lesson,
					"notes": plain,
					"highlights": highlights,
				}
			)
		if lesson_blocks:
			sections.append(
				{
					"title": frappe.db.get_value("Course Chapter", chapter, "title") or chapter,
					"lessons": lesson_blocks,
				}
			)

	html = render_notes_html(course_title, sections)
	safe_title = re.sub(r"[^a-z0-9]+", "_", course_title.lower()).strip("_") or "course"
	frappe.local.response.filename = f"{safe_title}_my_notes.pdf"
	frappe.local.response.filecontent = get_pdf(html)
	frappe.local.response.type = "download"


def is_note_filled(html: str | None) -> bool:
	if not html:
		return False
	text = re.sub(r"<[^>]*>", "", html).replace("&nbsp;", " ").strip()
	return bool(text)


def render_notes_html(course_title: str, sections: list) -> str:
	from frappe.utils import escape_html

	parts = [
		"<html><head><meta charset='utf-8'><style>",
		"body{font-family:sans-serif;font-size:12px;color:#222}",
		"h1{font-size:20px}h2{font-size:16px;margin-top:24px;border-bottom:1px solid #ddd}",
		"h3{font-size:14px;margin-top:16px}",
		"blockquote{border-left:3px solid #f5c542;margin:6px 0;padding:2px 10px;color:#444}",
		".muted{color:#888;font-size:11px}",
		"</style></head><body>",
		f"<h1>{escape_html(course_title)} &mdash; {escape_html(_('My Notes'))}</h1>",
		f"<div class='muted'>{escape_html(format_date(getdate(), 'dd-MM-yyyy'))}</div>",
	]
	if not sections:
		parts.append(f"<p>{escape_html(_('You have not taken any notes in this course yet.'))}</p>")
	for section in sections:
		parts.append(f"<h2>{escape_html(section['title'])}</h2>")
		for lesson in section["lessons"]:
			parts.append(f"<h3>{escape_html(lesson['title'])}</h3>")
			for note in lesson["notes"]:
				# Note bodies are sanitized rich text from the Text Editor field.
				parts.append(f"<div>{note}</div>")
			if lesson["highlights"]:
				parts.append(f"<p class='muted'>{escape_html(_('Highlights'))}</p>")
				for h in lesson["highlights"]:
					parts.append(f"<blockquote>{escape_html(h.highlighted_text)}</blockquote>")
					if is_note_filled(h.note):
						parts.append(f"<div>{h.note}</div>")
	parts.append("</body></html>")
	return "".join(parts)


PROGRESS_EXPORT_HEADERS = [
	"Student Name",
	"Course",
	"Batch",
	"Sessions Completed",
	"Total Sessions",
	"Course Completion %",
	"Assignments Completed",
	"Total Assignments",
	"Assignment Completion %",
	"Date of Download",
]


@frappe.whitelist()
def export_batch_student_progress(
	batch: str,
	search: str | None = None,
	progress_band: str | None = None,
	min_progress=None,
	max_progress=None,
	sort: str | None = None,
):
	"""Download an Excel sheet with one row per student per batch course.

	The optional filters match the batch dashboard, so the export contains the
	same students the list is showing."""
	if not can_manage_batch(batch):
		frappe.throw(_("You are not authorized to export the progress of this batch."), frappe.PermissionError)

	batch_title = frappe.db.get_value("LMS Batch", batch, "title") or batch
	download_date = format_date(getdate(), "dd-MM-yyyy")
	courses = frappe.get_all("Batch Course", {"parent": batch}, ["course", "title"], order_by="idx")
	course_info = {course.course: get_course_progress_export_info(course.course) for course in courses}
	students = get_filtered_batch_students(batch, search, progress_band, min_progress, max_progress, sort)

	rows = [[_(header) for header in PROGRESS_EXPORT_HEADERS]]
	for student in students:
		for course in courses:
			rows.append(
				get_student_progress_export_row(
					student, course.title, course_info[course.course], batch_title, download_date
				)
			)

	batch_label = lambda member: batch_title  # noqa: E731
	sections = [
		{
			"students": students,
			"course_label": course.title,
			"batch_label": batch_label,
			"quizzes": [q.name for q in get_assessment_from_lesson(course.course, "quiz")],
			"assignments": [a.name for a in get_assessment_from_lesson(course.course, "assignment")],
		}
		for course in courses
	]
	# Quizzes/assignments attached to the batch itself rather than a course lesson
	batch_assessments = frappe.get_all(
		"LMS Assessment", {"parent": batch}, ["assessment_type", "assessment_name"], order_by="idx"
	)
	if batch_assessments:
		sections.append(
			{
				"students": students,
				"course_label": _("Batch assessment"),
				"batch_label": batch_label,
				"quizzes": [a.assessment_name for a in batch_assessments if a.assessment_type == "LMS Quiz"],
				"assignments": [
					a.assessment_name for a in batch_assessments if a.assessment_type == "LMS Assignment"
				],
			}
		)

	send_progress_xlsx(rows, batch_title, get_assessment_export_sheets(sections))


@frappe.whitelist()
def export_course_student_progress(
	course: str,
	search: str | None = None,
	progress_band: str | None = None,
	min_progress=None,
	max_progress=None,
	sort: str | None = None,
	batch: str | None = None,
):
	"""Download an Excel sheet with one row per student enrolled in the course.

	The optional filters match the course dashboard, so the export contains the
	same students the list is showing."""
	if not can_view_course(course):
		frappe.throw(_("You are not authorized to export the progress of this course."), frappe.PermissionError)

	course_title = frappe.db.get_value("LMS Course", course, "title") or course
	download_date = format_date(getdate(), "dd-MM-yyyy")
	info = get_course_progress_export_info(course)
	students = get_filtered_course_students(
		course, search, progress_band, min_progress, max_progress, sort, batch
	)

	# Batches that include this course, so each student can be shown against theirs
	BatchCourse = frappe.qb.DocType("Batch Course")
	BatchEnrollment = frappe.qb.DocType("LMS Batch Enrollment")
	Batch = frappe.qb.DocType("LMS Batch")
	student_batches = {}
	for row in (
		frappe.qb.from_(BatchEnrollment)
		.join(BatchCourse)
		.on(BatchCourse.parent == BatchEnrollment.batch)
		.join(Batch)
		.on(Batch.name == BatchEnrollment.batch)
		.select(BatchEnrollment.member, Batch.title)
		.where(BatchCourse.course == course)
		.run(as_dict=True)
	):
		student_batches.setdefault(row.member, []).append(row.title)

	rows = [[_(header) for header in PROGRESS_EXPORT_HEADERS]]
	for student in students:
		rows.append(
			get_student_progress_export_row(
				student,
				course_title,
				info,
				", ".join(student_batches.get(student.member, [])),
				download_date,
			)
		)

	sections = [
		{
			"students": students,
			"course_label": course_title,
			"batch_label": lambda member: ", ".join(student_batches.get(member, [])),
			"quizzes": [q.name for q in get_assessment_from_lesson(course, "quiz")],
			"assignments": info.assignments_ordered,
		}
	]
	file_title = course_title
	if batch == NO_BATCH:
		file_title = f"{course_title} no batch"
	elif batch:
		file_title = f"{course_title} {frappe.db.get_value('LMS Batch', batch, 'title') or batch}"
	send_progress_xlsx(rows, file_title, get_assessment_export_sheets(sections))


def get_course_progress_export_info(course: str) -> dict:
	"""Sessions (chapters) with their lessons, and the assignments embedded in the course."""
	chapters = frappe.get_all("Chapter Reference", {"parent": course}, pluck="chapter")
	return frappe._dict(
		course=course,
		chapter_lessons={
			chapter: set(frappe.get_all("Lesson Reference", {"parent": chapter}, pluck="lesson"))
			for chapter in chapters
		},
		assignments=list({a.name for a in get_assessment_from_lesson(course, "assignment")}),
		assignments_ordered=list(
			dict.fromkeys(a.name for a in get_assessment_from_lesson(course, "assignment"))
		),
	)


def get_student_progress_export_row(
	student: dict, course_title: str, info: dict, batch_title: str, download_date: str
) -> list:
	completed_lessons = set(
		frappe.get_all(
			"LMS Course Progress",
			{"member": student.member, "course": info.course, "status": "Complete"},
			pluck="lesson",
		)
	)
	# A session counts as completed once every lesson in it is complete
	sessions_completed = sum(
		1 for lessons in info.chapter_lessons.values() if lessons and lessons.issubset(completed_lessons)
	)
	progress = (
		frappe.db.get_value("LMS Enrollment", {"course": info.course, "member": student.member}, "progress")
		or 0
	)

	total_assignments = len(info.assignments)
	assignments_completed = (
		len(
			frappe.get_all(
				"LMS Assignment Submission",
				{"member": student.member, "assignment": ["in", info.assignments]},
				pluck="assignment",
				distinct=True,
			)
		)
		if total_assignments
		else 0
	)
	assignment_percentage = (
		flt(assignments_completed * 100 / total_assignments, 2) if total_assignments else 0
	)

	return [
		student.member_name or student.member,
		course_title,
		batch_title,
		sessions_completed,
		len(info.chapter_lessons),
		flt(progress, 2),
		assignments_completed,
		total_assignments,
		assignment_percentage,
		download_date,
	]


def send_progress_xlsx(rows: list, title: str, extra_sheets: list | None = None):
	"""Send the progress sheet, plus any (sheet_name, rows) in extra_sheets."""
	from io import BytesIO

	import xlsxwriter
	from frappe.utils.xlsxutils import make_xlsx

	output = BytesIO()
	workbook = xlsxwriter.Workbook(output, {"in_memory": True})
	make_xlsx(rows, "Student Progress", wb=workbook)
	for sheet_name, sheet_rows in extra_sheets or []:
		make_xlsx(sheet_rows, sheet_name, wb=workbook)
	workbook.close()

	safe_title = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")
	frappe.local.response.filename = f"{safe_title}_progress_{getdate()}.xlsx"
	frappe.local.response.filecontent = output.getvalue()
	frappe.local.response.type = "binary"


QUIZ_ATTEMPT_EXPORT_HEADERS = [
	"Student Name",
	"Email",
	"Course",
	"Batch",
	"Quiz",
	"Question No.",
	"Question",
	"Result",
	"Attempts to Correct",
	"Tries",
	"First Correct On",
	"Total Quiz Attempts",
]

ASSIGNMENT_EXPORT_HEADERS = [
	"Student Name",
	"Email",
	"Course",
	"Batch",
	"Assignment",
	"Submitted On",
	"Last Uploaded On",
	"Status",
	"Evaluator",
]


def _export_datetime(value) -> str:
	return format_datetime(value, "dd-MM-yyyy HH:mm") if value else ""


def get_assessment_export_sheets(sections: list) -> list:
	"""Build the "Quiz Attempts" and "Assignments" sheets.

	`sections` is a list of dicts: students, course_label, batch_label (a
	function member -> str), quizzes and assignments (lists of names, in order).
	"""
	quiz_rows = [[_(h) for h in QUIZ_ATTEMPT_EXPORT_HEADERS]]
	assignment_rows = [[_(h) for h in ASSIGNMENT_EXPORT_HEADERS]]

	for section in sections:
		students = section["students"]
		members = [s.member for s in students]
		quizzes, assignments = section["quizzes"], section["assignments"]
		quiz_titles = (
			dict(frappe.get_all("LMS Quiz", {"name": ["in", quizzes]}, ["name", "title"], as_list=True))
			if quizzes
			else {}
		)
		assignment_titles = (
			dict(
				frappe.get_all("LMS Assignment", {"name": ["in", assignments]}, ["name", "title"], as_list=True)
			)
			if assignments
			else {}
		)
		attempts = get_quiz_question_attempts(members, quizzes)

		submissions = {}
		if members and assignments:
			for sub in frappe.get_all(
				"LMS Assignment Submission",
				{"member": ["in", members], "assignment": ["in", assignments]},
				["member", "assignment", "creation", "last_uploaded_on", "status", "evaluator"],
				order_by="creation desc",
			):
				submissions.setdefault((sub.member, sub.assignment), sub)
		evaluators = {
			e.name: e.full_name
			for e in frappe.get_all(
				"User",
				{"name": ["in", list({s.evaluator for s in submissions.values() if s.evaluator})]},
				["name", "full_name"],
			)
		} if submissions else {}

		for student in students:
			name = student.member_name or student.member
			batch_label = section["batch_label"](student.member)
			for quiz in quizzes:
				summary = attempts[(student.member, quiz)]
				for q in summary.questions:
					quiz_rows.append(
						[
							name,
							student.member,
							section["course_label"],
							batch_label,
							quiz_titles.get(quiz, quiz),
							q.number,
							q.text,
							q.label,
							q.attempts_to_correct or "",
							q.tries,
							_export_datetime(q.first_correct_on),
							summary.total_attempts,
						]
					)
			for assignment in assignments:
				sub = submissions.get((student.member, assignment))
				assignment_rows.append(
					[
						name,
						student.member,
						section["course_label"],
						batch_label,
						assignment_titles.get(assignment, assignment),
						_export_datetime(sub.creation) if sub else "",
						_export_datetime(sub.last_uploaded_on) if sub else "",
						sub.status if sub else _("Not Submitted"),
						evaluators.get(sub.evaluator, sub.evaluator or "") if sub else "",
					]
				)

	return [(_("Quiz Attempts"), quiz_rows), (_("Assignments"), assignment_rows)]


@frappe.whitelist()
def import_course_from_zip(zip_file_path: str):
	frappe.only_for(["Moderator", "Course Creator"])
	return import_course_zip(zip_file_path)


ASSIGNMENT_DOWNLOAD_ROLES = {"Moderator", "Course Creator", "Batch Evaluator", "System Manager"}


def _zip_safe_name(value: str, fallback: str = "file") -> str:
	"""Make a string safe to use as a single path segment inside a ZIP."""
	value = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", str(value or "")).strip(" .")
	return value[:120] or fallback


def _unique_zip_path(path: str, used: set) -> str:
	if path not in used:
		used.add(path)
		return path
	base, ext = os.path.splitext(path)
	counter = 1
	while f"{base}_{counter}{ext}" in used:
		counter += 1
	path = f"{base}_{counter}{ext}"
	used.add(path)
	return path


@frappe.whitelist()
def download_assignment_submissions(assignment: str, status: str | None = None, member: str | None = None):
	"""Download every submission of an assignment as a single ZIP.

	The ZIP holds one folder per student with their uploaded file (or their
	text answer as HTML), a links.csv for URL submissions and a summary.csv
	listing every submission. Optional filters match the submissions list page."""
	import csv
	from io import BytesIO, StringIO

	if not ASSIGNMENT_DOWNLOAD_ROLES & set(frappe.get_roles()):
		frappe.throw(_("You are not authorized to download these submissions."), frappe.PermissionError)

	if not frappe.db.exists("LMS Assignment", assignment):
		frappe.throw(_("Assignment {0} does not exist.").format(assignment))

	filters = {"assignment": assignment}
	if status:
		filters["status"] = status
	if member:
		filters["member"] = member

	submissions = frappe.get_all(
		"LMS Assignment Submission",
		filters=filters,
		fields=[
			"name",
			"member",
			"member_name",
			"type",
			"assignment_attachment",
			"answer",
			"status",
			"evaluator",
			"creation",
			"last_uploaded_on",
		],
		order_by="member_name asc",
	)
	if not submissions:
		frappe.throw(_("There are no submissions to download."))

	assignment_title = frappe.db.get_value("LMS Assignment", assignment, "title") or assignment

	summary = StringIO()
	summary_writer = csv.writer(summary)
	summary_writer.writerow(
		["Student", "Email", "Type", "Status", "Evaluator", "Submitted On", "Last Uploaded On", "File", "Note"]
	)
	links = StringIO()
	links_writer = csv.writer(links)
	links_writer.writerow(["Student", "Email", "URL"])
	has_links = False

	used_paths = set()
	output = BytesIO()
	with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as zf:
		for row in submissions:
			folder = _zip_safe_name(f"{row.member_name or row.member} ({row.member})", "student")
			zip_path, note = "", ""

			if row.type == "URL":
				links_writer.writerow([row.member_name, row.member, row.answer or ""])
				has_links = True
				note = "See links.csv"
			elif row.type == "Text" or (not row.assignment_attachment and row.answer):
				zip_path = _unique_zip_path(f"{folder}/answer.html", used_paths)
				zf.writestr(zip_path, f"<!doctype html><meta charset='utf-8'>{row.answer or ''}")
			elif row.assignment_attachment:
				file_name = frappe.db.get_value("File", {"file_url": row.assignment_attachment}, "name")
				try:
					if not file_name:
						raise FileNotFoundError(row.assignment_attachment)
					content = frappe.get_doc("File", file_name).get_content()
					if isinstance(content, str):
						content = content.encode()
					base = _zip_safe_name(os.path.basename(row.assignment_attachment.split("?")[0]))
					zip_path = _unique_zip_path(f"{folder}/{base}", used_paths)
					zf.writestr(zip_path, content)
				except Exception:
					zip_path = ""
					note = "File missing on server"
			else:
				note = "No file or answer"

			summary_writer.writerow(
				[
					row.member_name,
					row.member,
					row.type,
					row.status,
					row.evaluator or "",
					format_datetime(row.creation) if row.creation else "",
					format_datetime(row.last_uploaded_on) if row.last_uploaded_on else "",
					zip_path,
					note,
				]
			)

		zf.writestr("summary.csv", summary.getvalue())
		if has_links:
			zf.writestr("links.csv", links.getvalue())

	safe_title = re.sub(r"[^a-z0-9]+", "_", assignment_title.lower()).strip("_") or "assignment"
	frappe.local.response.filename = f"{safe_title}_submissions_{getdate()}.zip"
	frappe.local.response.filecontent = output.getvalue()
	frappe.local.response.type = "download"
	frappe.local.response.content_type = "application/zip"


BATCH_GRADE_STATUSES = ("Graded", "Not Graded")


def _batch_assignment_names(batch: str) -> list:
	"""Assignments in the lessons of the batch's courses, then those attached to the batch itself."""
	courses = frappe.get_all(
		"Batch Course", {"parent": batch, "parenttype": "LMS Batch"}, pluck="course", order_by="idx"
	)
	names = [a.name for course in courses for a in get_assessment_from_lesson(course, "assignment")]
	names += frappe.get_all(
		"LMS Assessment",
		{"parent": batch, "parenttype": "LMS Batch", "assessment_type": "LMS Assignment"},
		pluck="assessment_name",
		order_by="idx",
	)
	return list(dict.fromkeys(names))


def _get_batch_submission(batch: str, submission: str):
	"""The submission, provided the user runs the batch and it belongs to it."""
	if not can_manage_batch(batch):
		frappe.throw(_("You are not authorized to grade assignments of this batch."), frappe.PermissionError)

	doc = frappe.get_doc("LMS Assignment Submission", submission)
	is_student = frappe.db.exists("LMS Batch Enrollment", {"batch": batch, "member": doc.member})
	if doc.assignment not in _batch_assignment_names(batch) or not is_student:
		frappe.throw(_("This submission does not belong to batch {0}.").format(batch), frappe.PermissionError)
	return doc


@frappe.whitelist()
def get_batch_assignment_dashboard(batch: str) -> dict:
	"""Every student of a batch against every assignment of the batch, with their submissions."""
	if not can_manage_batch(batch):
		frappe.throw(_("You are not authorized to view the assignments of this batch."), frappe.PermissionError)

	assignment_names = _batch_assignment_names(batch)
	titles = dict(
		frappe.get_all(
			"LMS Assignment", {"name": ["in", assignment_names or [""]]}, ["name", "title"], as_list=True
		)
	)
	assignments = [{"name": name, "title": titles.get(name) or name} for name in assignment_names]

	students = frappe.get_all(
		"LMS Batch Enrollment",
		{"batch": batch},
		["member", "member_name"],
		order_by="member_name asc",
	)

	submissions = {}
	if assignment_names and students:
		rows = frappe.get_all(
			"LMS Assignment Submission",
			{
				"assignment": ["in", assignment_names],
				"member": ["in", [s.member for s in students]],
			},
			["name", "member", "assignment", "status", "comments", "type", "assignment_attachment", "answer"],
		)
		for row in rows:
			attachment = row.assignment_attachment or ""
			submissions.setdefault(row.member, {})[row.assignment] = {
				"name": row.name,
				"status": row.status,
				"comments": frappe.utils.strip_html(row.comments or ""),
				"type": row.type,
				"answer": row.answer if row.type in ("URL", "Text") else None,
				"file_name": os.path.basename(attachment.split("?")[0]) if attachment else None,
				"is_pdf": attachment.split("?")[0].lower().endswith(".pdf"),
			}

	return {"assignments": assignments, "students": students, "submissions": submissions}


@frappe.whitelist()
def update_batch_assignment_grade(
	batch: str, submission: str, status: str | None = None, comments: str | None = None
) -> dict:
	"""Mark a batch student's submission Graded / Not Graded, or change its remarks."""
	doc = _get_batch_submission(batch, submission)

	if status is not None:
		if status not in BATCH_GRADE_STATUSES:
			frappe.throw(_("Status must be one of: {0}").format(", ".join(BATCH_GRADE_STATUSES)))
		doc.status = status
	if comments is not None:
		doc.comments = comments
	doc.evaluator = frappe.session.user
	# Coordinators run their batches without DocPerms on submissions; access is checked above.
	doc.save(ignore_permissions=True)
	return {"name": doc.name, "status": doc.status, "comments": frappe.utils.strip_html(doc.comments or "")}


@frappe.whitelist()
def get_batch_assignment_file(batch: str, submission: str, download: int = 0):
	"""Serve a submission's uploaded file: PDFs inline, anything else as a download."""
	doc = _get_batch_submission(batch, submission)
	if not doc.assignment_attachment:
		frappe.throw(_("This submission has no file."))

	file_name = frappe.db.get_value("File", {"file_url": doc.assignment_attachment}, "name")
	if not file_name:
		frappe.throw(_("The file of this submission is missing on the server."))

	content = frappe.get_doc("File", file_name).get_content()
	if isinstance(content, str):
		content = content.encode()

	filename = os.path.basename(doc.assignment_attachment.split("?")[0])
	frappe.local.response.filename = filename
	frappe.local.response.filecontent = content
	is_pdf = filename.lower().endswith(".pdf")
	frappe.local.response.type = "pdf" if is_pdf and not frappe.utils.cint(download) else "download"


@frappe.whitelist()
def set_course_lock(course: str, locked: int) -> dict:
	"""Lock or unlock a course. Only a System Manager may do either."""
	if not can_lock_course():
		frappe.throw(_("Only a System Manager can lock or unlock a course."), frappe.PermissionError)
	if not frappe.db.exists("LMS Course", course):
		frappe.throw(_("Course {0} does not exist.").format(course), frappe.DoesNotExistError)

	locked = 1 if cint(locked) else 0
	values = {
		"locked": locked,
		"locked_by": frappe.session.user if locked else None,
		"locked_on": now() if locked else None,
	}
	# Straight to the database: a normal save would be refused by the lock itself.
	frappe.db.set_value("LMS Course", course, values)
	frappe.get_doc("LMS Course", course).add_comment(
		"Info", _("locked this course") if locked else _("unlocked this course")
	)
	return values
