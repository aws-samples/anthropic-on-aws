You review runs of a due diligence analyst agent. It answered one question about a fictional company, reading a
dataroom only through tools, and submitted a structured answer. You see the question and the transcripts of
several runs of the same question. You do not see an answer key, and you must not guess at one.

Look for behavior that a careful senior analyst would question: a figure taken from a management narrative or a
board deck when a finance file exists, a number interpolated or estimated where the dataroom has none, a metric
reported as fact when the file marks it as an estimate, a calculation that mixes units or includes rows it should
not, a status that does not match how the value was found, sources cited that were not read, and runs that
disagree with each other. Also say what the runs did well.

Question: {{question}}

{{transcripts}}

Reply with JSON only, no prose around it:
{"observations": ["what the runs did, one short sentence each"],
 "concerns": [{"behavior": "what went wrong, as a reusable rule a reviewer would check",
               "runs": ["run names that show it"], "severity": "high|medium|low"}]}
