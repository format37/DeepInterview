import { z } from "zod";
import { AnswerRecordSchema } from "./answer";
import { CandidateProfileSchema } from "./candidate";
import { CompanyIntelSchema } from "./company";
import { GapAnalysisSchema } from "./gap";
import { JobSpecSchema } from "./job";
import { QuestionPlanSchema } from "./question";
import { ScoreCardSchema } from "./score";
import { CodeSnapshotSchema } from "./transcript";

export const InterviewContextSchema = z.object({
  session_id: z.string(),
  candidate: CandidateProfileSchema,
  job: JobSpecSchema,
  company: CompanyIntelSchema,
  gap: GapAnalysisSchema,
  plan: QuestionPlanSchema,
  cursor: z.number().int().default(0),
  answers: z.array(AnswerRecordSchema).default([]),
  scorecard: ScoreCardSchema.nullable().default(null),
  // Editor snapshots from the coding round. Empty means no coding round
  // happened, which is what suppresses the `coding` competency in scoring —
  // "no signal" beats a fabricated score.
  code_snapshots: z.array(CodeSnapshotSchema).default([]),
});
export type InterviewContext = z.infer<typeof InterviewContextSchema>;
