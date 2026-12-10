"""Checks run on each submit_answer call before it is accepted.

check_submission(answer, files_read) returns a list of problems. An empty list accepts the answer. A non-empty list
goes back to the agent as an error result, and the agent can submit again. answer is the submit_answer input;
files_read is the list of dataroom paths the agent has read in this session, in order.
"""


def check_submission(answer, files_read):
    return []
