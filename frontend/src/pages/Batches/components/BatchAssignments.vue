<template>
	<div class="p-5">
		<div class="flex items-center justify-between gap-x-2 mb-4">
			<div class="text-lg text-ink-gray-9 font-semibold">
				{{ __('Assignments') }}
			</div>
			<FormControl
				v-model="searchFilter"
				:placeholder="__('Search by name')"
				type="text"
				class="w-60"
			/>
		</div>

		<div v-if="dashboard.loading && !dashboard.data" class="text-ink-gray-5">
			{{ __('Loading...') }}
		</div>
		<div v-else-if="!assignments.length" class="text-ink-gray-7">
			{{ __('No assignments in this batch or its courses') }}
		</div>
		<div v-else-if="!students.length" class="text-ink-gray-7">
			{{ __('No students enrolled in this batch') }}
		</div>
		<div v-else class="border rounded-lg overflow-auto max-h-[75vh]">
			<table class="min-w-full text-sm text-ink-gray-8 border-collapse">
				<thead class="bg-surface-gray-2 sticky top-0 z-10">
					<tr>
						<th
							class="sticky left-0 bg-surface-gray-2 text-left font-medium px-3 py-2 border-b min-w-48"
						>
							{{ __('Student Name') }}
						</th>
						<template v-for="assignment in assignments" :key="assignment.name">
							<th
								class="text-left font-medium px-3 py-2 border-b border-l min-w-52"
							>
								{{ assignment.title }}
							</th>
							<th class="text-left font-medium px-3 py-2 border-b min-w-56">
								{{ __('Remarks') }}
							</th>
						</template>
					</tr>
				</thead>
				<tbody>
					<tr
						v-for="student in filteredStudents"
						:key="student.member"
						class="hover:bg-surface-gray-1"
					>
						<td
							class="sticky left-0 bg-surface-white px-3 py-2 border-b align-top"
						>
							<div class="font-medium text-ink-gray-9">
								{{ student.member_name || student.member }}
							</div>
							<div class="text-xs text-ink-gray-5">{{ student.member }}</div>
						</td>
						<template v-for="assignment in assignments" :key="assignment.name">
							<template v-if="getSubmission(student, assignment)">
								<td class="px-3 py-2 border-b border-l align-top">
									<div class="flex flex-col gap-y-2">
										<button
											class="flex items-center gap-x-1 text-left text-ink-blue-3 hover:underline truncate max-w-52"
											:title="submissionLabel(getSubmission(student, assignment))"
											@click="openSubmission(student, getSubmission(student, assignment))"
										>
											<component
												:is="submissionIcon(getSubmission(student, assignment))"
												class="size-4 shrink-0 stroke-1.5"
											/>
											<span class="truncate">
												{{ submissionLabel(getSubmission(student, assignment)) }}
											</span>
										</button>
										<select
											class="form-select text-sm rounded py-1"
											:class="
												gradeValue(getSubmission(student, assignment)) === 'Graded'
													? 'bg-surface-green-2 text-ink-green-3'
													: 'bg-surface-amber-2 text-ink-amber-3'
											"
											:value="gradeValue(getSubmission(student, assignment))"
											:disabled="saving.has(getSubmission(student, assignment).name)"
											@change="
												updateGrade(getSubmission(student, assignment), {
													status: $event.target.value,
												})
											"
										>
											<option value="Not Graded">{{ __('Not Graded') }}</option>
											<option value="Graded">{{ __('Graded') }}</option>
										</select>
									</div>
								</td>
								<td class="px-3 py-2 border-b align-top">
									<textarea
										class="form-textarea w-full text-sm rounded resize-y"
										rows="2"
										:placeholder="__('Add remarks')"
										:value="getSubmission(student, assignment).comments"
										:disabled="saving.has(getSubmission(student, assignment).name)"
										@change="
											updateGrade(getSubmission(student, assignment), {
												comments: $event.target.value,
											})
										"
									></textarea>
								</td>
							</template>
							<template v-else>
								<td class="px-3 py-2 border-b border-l align-top">
									<Badge theme="red">{{ __('Not Submitted') }}</Badge>
								</td>
								<td class="px-3 py-2 border-b align-top text-ink-gray-4">-</td>
							</template>
						</template>
					</tr>
				</tbody>
			</table>
		</div>
	</div>

	<Dialog
		v-model="showViewer"
		:options="{ title: viewerTitle, size: '5xl' }"
	>
		<template #body-content>
			<PDFViewer
				v-if="viewer?.kind === 'pdf'"
				:key="viewer.src"
				:src="viewer.src"
			/>
			<div
				v-else-if="viewer?.kind === 'text'"
				class="prose prose-sm max-w-none max-h-[70vh] overflow-y-auto"
				v-html="viewer.html"
			></div>
		</template>
	</Dialog>
</template>
<script setup>
import { computed, reactive, ref } from 'vue'
import { Badge, call, createResource, Dialog, FormControl, toast } from 'frappe-ui'
import { Download, FileText, Link as LinkIcon, Type } from 'lucide-vue-next'
import PDFViewer from '@/components/PDFViewer.vue'

const props = defineProps({
	batch: {
		type: Object,
		required: true,
	},
})

const searchFilter = ref('')
const saving = reactive(new Set())
const showViewer = ref(false)
const viewer = ref(null)

const batchName = computed(() => props.batch.data?.name)

const dashboard = createResource({
	url: 'lms.lms.api.get_batch_assignment_dashboard',
	params: { batch: batchName.value },
	auto: true,
})

const assignments = computed(() => dashboard.data?.assignments || [])
const students = computed(() => dashboard.data?.students || [])

const filteredStudents = computed(() => {
	const query = searchFilter.value.trim().toLowerCase()
	if (!query) return students.value
	return students.value.filter((student) =>
		`${student.member_name || ''} ${student.member}`.toLowerCase().includes(query)
	)
})

const getSubmission = (student, assignment) =>
	dashboard.data?.submissions?.[student.member]?.[assignment.name]

// Pass / Fail from the older grading flow count as graded here.
const gradeValue = (submission) =>
	['Graded', 'Pass', 'Fail'].includes(submission.status) ? 'Graded' : 'Not Graded'

const submissionLabel = (submission) => {
	if (submission.file_name) return submission.file_name
	if (submission.type === 'URL') return submission.answer || __('Link')
	return __('View answer')
}

const submissionIcon = (submission) => {
	if (submission.file_name) return submission.is_pdf ? FileText : Download
	if (submission.type === 'URL') return LinkIcon
	return Type
}

const fileUrl = (submission, download = 0) => {
	const params = new URLSearchParams({
		batch: batchName.value,
		submission: submission.name,
		download,
	})
	return `/api/method/lms.lms.api.get_batch_assignment_file?${params}`
}

const viewerTitle = computed(() => viewer.value?.title || '')

const openSubmission = (student, submission) => {
	const name = student.member_name || student.member
	if (submission.file_name) {
		if (submission.is_pdf) {
			viewer.value = {
				kind: 'pdf',
				src: fileUrl(submission),
				title: `${name} - ${submission.file_name}`,
			}
			showViewer.value = true
		} else {
			const link = document.createElement('a')
			link.href = fileUrl(submission, 1)
			link.download = submission.file_name
			document.body.appendChild(link)
			link.click()
			link.remove()
		}
	} else if (submission.type === 'URL' && submission.answer) {
		window.open(submission.answer, '_blank', 'noopener')
	} else {
		viewer.value = {
			kind: 'text',
			html: submission.answer || __('No answer submitted'),
			title: name,
		}
		showViewer.value = true
	}
}

const updateGrade = (submission, values) => {
	saving.add(submission.name)
	call('lms.lms.api.update_batch_assignment_grade', {
		batch: batchName.value,
		submission: submission.name,
		...values,
	})
		.then((data) => {
			submission.status = data.status
			submission.comments = data.comments
			toast.success(__('Saved'))
		})
		.catch((err) => {
			toast.error(err.messages?.[0] || __('Could not save the grade'))
			dashboard.reload()
		})
		.finally(() => saving.delete(submission.name))
}
</script>
