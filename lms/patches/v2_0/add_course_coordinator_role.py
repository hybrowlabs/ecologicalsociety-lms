from lms.install import create_coordinator_role, create_role
from lms.lms.api import give_discussions_permission


def execute():
	create_coordinator_role()
	# Coordinators search users to enrol them and post in batch and lesson discussions.
	create_role("User", "Course Coordinator", 0)
	give_discussions_permission()
