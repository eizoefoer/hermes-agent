def score(expected, answers):
    correct = 0
    attempted = 0
    for i in range(len(expected)):
        if answers[i] is None:
            continue
        if expected[i] == answers[i]:
            correct += 1
        attempted += 1
    return correct, attempted
