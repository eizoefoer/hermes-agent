# Practice: progress summary


def progress(expected, answers):
    correct = sum(1 for e, a in zip(expected, answers) if e == a)
    blanks = sum(1 for e, a in zip(expected, answers) if a is None)
    return correct, blanks
