# Copyright (c) 2022, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class BatchCourse(Document):
	"""Rows saved or deleted on their own (e.g. through the REST API) skip
	LMS Batch.validate, so the coordinator course check is repeated here."""

	def validate(self):
		old_course = frappe.db.get_value("Batch Course", self.name, "course") if self.name else None
		self._check_coordinator(remove=old_course, add=self.course)

	def on_trash(self):
		self._check_coordinator(remove=self.course)

	def _check_coordinator(self, remove=None, add=None):
		if self.parenttype != "LMS Batch":
			return
		from lms.lms.coordinator import validate_batch_courses

		saved = frappe.get_all(
			"Batch Course", {"parent": self.parent, "parenttype": "LMS Batch"}, pluck="course"
		)
		after = [c for c in saved if c != remove] + ([add] if add else [])
		validate_batch_courses(_as_batch(after), before=_as_batch(saved))


def _as_batch(courses):
	return frappe._dict(courses=[frappe._dict(course=c) for c in courses])
