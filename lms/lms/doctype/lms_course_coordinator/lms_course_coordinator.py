# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class LMSCourseCoordinator(Document):
	def validate(self):
		if frappe.db.exists(
			"LMS Course Coordinator",
			{"coordinator": self.coordinator, "course": self.course, "name": ["!=", self.name]},
		):
			frappe.throw(_("{0} is already assigned to this course.").format(self.coordinator))
