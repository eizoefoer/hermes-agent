# Practice: questions to retry


def missed(expected, answers):
    return [i for i, (e, a) in enumerate(zip(expected, answers)) if a is not None and a != e]
