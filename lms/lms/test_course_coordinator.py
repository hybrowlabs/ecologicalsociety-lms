from unittest.mock import patch

import frappe
import frappe.client
from frappe.utils import add_days, nowdate

from lms.lms.api import (
	delete_batch,
	delete_lesson,
	get_batch_students_progress,
	get_course_students_progress,
	save_course_coordinator_assignments,
	save_role,
	send_batch_student_message,
	set_member_lesson_progress,
	upsert_chapter,
)
from lms.lms.test_helpers import BaseTestUtils
from lms.lms.utils import (
	can_manage_batch,
	can_modify_course,
	can_view_course,
	get_batch_details,
	get_batches,
	get_course_details,
	get_lesson,
)

COORDINATOR = "coord.one@example.com"


class TestCourseCoordinator(BaseTestUtils):
	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self._create_user("frappe@example.com", "Frappe", "Admin", ["Moderator"])
		self._create_evaluator()
		self.coordinator = self._create_user(
			COORDINATOR, "Coord", "One", ["Course Coordinator", "LMS Student"]
		)
		self.student = self._create_user("coord.student@example.com", "Coord", "Student", ["LMS Student"])

		self.assigned = self._create_course("Coordinator Assigned Course")
		self.other = self._create_course("Coordinator Other Course")
		chapter = self._create_chapter("Coordinator Chapter", self.assigned.name)
		self.lesson = self._create_lesson("Coordinator Lesson", chapter.name, self.assigned.name)
		self._create_lesson_reference(chapter.name, self.lesson.name)
		self._create_chapter_reference(self.assigned.name, chapter.name)

		self.managed = self._create_batch(self.assigned.name, title="Coordinator Managed Batch")
		self.unmanaged = self._create_batch(self.other.name, title="Coordinator Unmanaged Batch")

		frappe.set_user("frappe@example.com")
		save_course_coordinator_assignments(COORDINATOR, [self.assigned.name])
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.delete("LMS Course Coordinator", {"coordinator": COORDINATOR})
		for batch in frappe.get_all("LMS Batch", {"owner": COORDINATOR}, pluck="name"):
			frappe.delete_doc("LMS Batch", batch, force=True)
		frappe.db.delete("LMS Batch Enrollment", {"member": self.student.name})
		frappe.db.delete("LMS Enrollment", {"member": self.student.name})
		frappe.db.delete("LMS Batch Message Log", {"batch": self.managed.name})
		super().tearDown()

	def as_coordinator(self):
		frappe.set_user(COORDINATOR)

	# Courses: read only, assigned only
	def test_course_access_is_read_only_and_scoped(self):
		self.as_coordinator()
		self.assertTrue(can_view_course(self.assigned.name))
		self.assertFalse(can_modify_course(self.assigned.name))
		self.assertFalse(can_view_course(self.other.name))
		self.assertTrue(frappe.has_permission("LMS Course", "read", self.assigned.name))
		self.assertFalse(frappe.has_permission("LMS Course", "read", self.other.name))
		self.assertFalse(frappe.has_permission("LMS Course", "write", self.assigned.name))
		self.assertEqual(frappe.get_list("LMS Course", pluck="name"), [self.assigned.name])

	def test_can_read_unpublished_lesson_and_dashboard(self):
		frappe.db.set_value("LMS Course", self.assigned.name, "published", 0)
		self.as_coordinator()
		self.assertEqual(get_course_details(self.assigned.name).name, self.assigned.name)
		self.assertEqual(get_lesson(self.assigned.name, 1, 1).name, self.lesson.name)
		self.assertIn("students", get_course_students_progress(self.assigned.name))
		with self.assertRaises(frappe.PermissionError):
			get_course_students_progress(self.other.name)

	def test_cannot_change_course_content_or_progress(self):
		self.as_coordinator()
		with self.assertRaises(frappe.PermissionError):
			upsert_chapter("New chapter", self.assigned.name, False)
		with self.assertRaises(frappe.PermissionError):
			delete_lesson(self.lesson.name, self.lesson.chapter)
		with self.assertRaises(frappe.PermissionError):
			set_member_lesson_progress(self.assigned.name, self.student.name, [self.lesson.name])
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc("Course Lesson", self.lesson.name).save()

	def test_cannot_change_roles(self):
		self.as_coordinator()
		with self.assertRaises(frappe.PermissionError):
			save_role(self.student.name, "Moderator", 1)
		with self.assertRaises(frappe.PermissionError):
			save_course_coordinator_assignments(COORDINATOR, [self.other.name])

	# Batches
	def test_batches_follow_assigned_courses(self):
		self.as_coordinator()
		self.assertTrue(can_manage_batch(self.managed.name))
		self.assertFalse(can_manage_batch(self.unmanaged.name))
		self.assertTrue(frappe.has_permission("LMS Batch", "write", self.managed.name))
		self.assertFalse(frappe.has_permission("LMS Batch", "write", self.unmanaged.name))
		self.assertFalse(frappe.has_permission("LMS Batch", "delete", self.managed.name))
		self.assertEqual(frappe.get_list("LMS Batch", pluck="name"), [self.managed.name])
		self.assertEqual([b.name for b in get_batches()], [self.managed.name])
		self.assertTrue(get_batch_details(self.managed.name).can_manage)
		with self.assertRaises(frappe.PermissionError):
			delete_batch(self.managed.name)

	def test_create_batch_only_with_assigned_courses(self):
		self.as_coordinator()
		batch = self.new_batch("Coordinator Own Batch", [self.assigned.name])
		self.assertTrue(can_manage_batch(batch.name))
		with self.assertRaises(frappe.PermissionError):
			self.new_batch("Coordinator Bad Batch", [self.other.name])

	def test_empty_new_batch_stays_with_its_creator(self):
		self.as_coordinator()
		batch = self.new_batch("Coordinator Empty Batch", [])
		self.assertTrue(can_manage_batch(batch.name))
		batch.reload()
		batch.append("courses", {"course": self.assigned.name})
		batch.save()
		self.assertTrue(can_manage_batch(batch.name))

	def test_mixed_batch_is_managed_but_other_courses_are_locked(self):
		frappe.set_user("Administrator")
		self.managed.append("courses", {"course": self.other.name})
		self.managed.save()

		self.as_coordinator()
		batch = frappe.get_doc("LMS Batch", self.managed.name)
		batch.description = "Changed by the coordinator"
		batch.save()

		batch.courses = [row for row in batch.courses if row.course != self.other.name]
		with self.assertRaises(frappe.PermissionError):
			batch.save()

		# The portal removes rows through frappe.client.delete, which saves the batch.
		other_row = self.course_row(self.other.name)
		with self.assertRaises(frappe.PermissionError):
			frappe.client.delete("Batch Course", other_row)
		own_row = self.course_row(self.assigned.name)
		frappe.client.delete("Batch Course", own_row)
		self.assertFalse(frappe.db.exists("Batch Course", own_row))

	def test_cannot_add_unassigned_course_row_directly(self):
		self.as_coordinator()
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(
				{
					"doctype": "Batch Course",
					"parent": self.managed.name,
					"parenttype": "LMS Batch",
					"parentfield": "courses",
					"course": self.other.name,
				}
			).insert()

	# Students and messages
	def test_enrol_students_only_in_managed_batches(self):
		frappe.db.set_value("LMS Course", self.assigned.name, "published", 0)
		self.as_coordinator()
		self.enrol(self.managed.name)
		self.assertTrue(
			frappe.db.exists("LMS Enrollment", {"member": self.student.name, "course": self.assigned.name})
		)
		with self.assertRaises(frappe.PermissionError):
			self.enrol(self.unmanaged.name)

	def test_dashboard_and_bulk_progress_mail(self):
		self.enrol(self.managed.name)
		self.as_coordinator()
		self.assertEqual(get_batch_students_progress(self.managed.name)["total"], 1)
		with patch("frappe.sendmail") as sendmail:
			send_batch_student_message(self.managed.name, [self.student.name], "Hi", "Keep going", 1, 1)
		sendmail.assert_called_once()
		with self.assertRaises(frappe.PermissionError):
			get_batch_students_progress(self.unmanaged.name)
		with self.assertRaises(frappe.PermissionError):
			send_batch_student_message(self.unmanaged.name, [self.student.name], "Hi", "Hello")

	def test_announcement_permission(self):
		self.as_coordinator()
		self.assertTrue(frappe.has_permission("LMS Batch", "email", self.managed.name))
		self.assertFalse(frappe.has_permission("LMS Batch", "email", self.unmanaged.name))

	def test_live_classes_are_view_only(self):
		self.as_coordinator()
		self.assertFalse(frappe.has_permission("LMS Live Class", "create"))
		with self.assertRaises(frappe.PermissionError):
			from lms.lms.doctype.lms_batch.lms_batch import create_google_meet_live_class

			create_google_meet_live_class(self.managed.name, "x", "Class", 60, nowdate(), "10:00", "UTC")

	# Existing roles
	def test_moderator_and_student_unchanged(self):
		frappe.set_user("frappe@example.com")
		self.assertTrue(can_manage_batch(self.unmanaged.name))
		self.assertTrue(frappe.has_permission("LMS Batch", "delete", self.unmanaged.name))
		self.assertEqual(
			set(frappe.get_list("LMS Batch", filters={"name": ["like", "coordinator%"]}, pluck="name")),
			{self.managed.name, self.unmanaged.name},
		)
		frappe.set_user(self.student.name)
		self.assertFalse(can_manage_batch(self.managed.name))
		self.assertFalse(frappe.has_permission("LMS Batch", "write", self.managed.name))

	def test_removing_role_removes_assignments(self):
		frappe.set_user("frappe@example.com")
		save_role(COORDINATOR, "Course Coordinator", 0)
		self.assertFalse(frappe.db.exists("LMS Course Coordinator", {"coordinator": COORDINATOR}))
		frappe.set_user(COORDINATOR)
		self.assertFalse(can_view_course(self.assigned.name))

	def course_row(self, course):
		return frappe.db.get_value("Batch Course", {"parent": self.managed.name, "course": course})

	def enrol(self, batch):
		doc = {"doctype": "LMS Batch Enrollment", "batch": batch, "member": self.student.name}
		frappe.get_doc(doc).insert()

	def new_batch(self, title, courses):
		batch = frappe.get_doc(
			{
				"doctype": "LMS Batch",
				"title": title,
				"start_date": nowdate(),
				"end_date": add_days(nowdate(), 10),
				"start_time": "09:00:00",
				"end_time": "11:00:00",
				"timezone": "Asia/Kolkata",
				"description": "Coordinator batch",
				"batch_details": "Coordinator batch",
				"instructors": [{"instructor": "frappe@example.com"}],
				"courses": [{"course": course} for course in courses],
			}
		).insert()
		return batch
