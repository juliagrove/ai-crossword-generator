# crossword/views.py
import json

from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .observability import error_diagnostics, generation_context, timed_stage
from .models import SavedCrossword
from .services.crossword_service import crossword_service


def home(request):
    if request.method != "POST":
        return render(request, "crossword/home.html")

    category = request.POST.get("user_input", "")
    size = request.POST.get("crossword-size", "small")
    mode = request.POST.get("generation-mode", "fast")
    if mode not in ("fast", "deep"):
        return JsonResponse({"error": "Generation mode must be fast or deep."}, status=400)
    with generation_context() as generation_id, timed_stage("request", size=size, generation_mode=mode) as details:
        error_message = None
        generation_error_message = None
        status_code = 200
        retry_after = None
        crossword_grid, across_clues, down_clues = [], [], []
        try:
            crossword_grid, across_clues, down_clues = crossword_service.generate(
                category, size=size, mode=mode
            )
        except Exception as exc:
            error_message = str(exc)
            diagnosis = error_diagnostics(exc)
            details.update(diagnosis)
            if diagnosis.get("error_code") == "rate_limited":
                status_code = 429
                retry_after = diagnosis.get("retry_after_seconds")
                generation_error_message = "Puzzle generation is temporarily rate-limited. "
                generation_error_message += (
                    f"Please try again in {retry_after} seconds."
                    if retry_after else "Please wait a little before trying again."
                )
            else:
                status_code = 500
                generation_error_message = "We couldn’t generate this puzzle. Please try again."

        context = {
            "crossword_grid": crossword_grid,
            "across_clues": across_clues,
            "down_clues": down_clues,
            "error_message": error_message,
            "generation_error_message": generation_error_message,
            "category": category,
            "progress_grid": [],
            "from_saved": False,
        }
        template = (
            "crossword/crossword_partial.html"
            if request.headers.get("X-Requested-With") == "XMLHttpRequest"
            else "crossword/crossword.html"
        )
        with timed_stage("response.render"):
            response = render(request, template, context, status=status_code)
        response["X-Crossword-Generation-ID"] = generation_id
        if retry_after is not None:
            response["Retry-After"] = str(retry_after)
        details.update(outcome="error" if error_message else "success", status_code=response.status_code)
        return response


def signup(request):
    if request.method == "POST":
        form = UserCreationForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, "Account created successfully! Please log in.")
            return redirect("login")
    else:
        form = UserCreationForm()

    return render(request, "registration/signup.html", {"form": form})


def logout_view(request):
    logout(request)
    return redirect("crossword:home")


@login_required
@require_POST
def save_crossword(request):
    try:
        data = json.loads(request.body.decode("utf-8"))

        category = data.get("category")
        solution_grid = data.get("solution_grid")
        progress_grid = data.get("progress_grid")
        across_clues = data.get("across_clues")
        down_clues = data.get("down_clues")

        if not solution_grid:
            return JsonResponse(
                {"success": False, "error": "Missing required fields"},
                status=400,
            )

        saved_crossword_id = data.get("saved_crossword_id")
        if saved_crossword_id:
            saved = get_object_or_404(SavedCrossword, pk=saved_crossword_id, user=request.user)
            saved.progress_grid = progress_grid
            saved.save()
        else:
            saved = SavedCrossword.objects.create(
                user=request.user,
                category=category,
                solution_grid=solution_grid,
                progress_grid=progress_grid,
                across_clues=across_clues,
                down_clues=down_clues,
            )

        return JsonResponse({"success": True, "id": saved.id})

    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=500)


# List the users saved crosswords/progress
@login_required
def saved_crosswords(request):
    sort = request.GET.get("sort", "newest")
    sort_options = {
        "newest": "-created_at",
        "oldest": "created_at",
        "az": "category",
        "za": "-category",
    }
    order = sort_options.get(sort, "-created_at")
    crosswords = SavedCrossword.objects.filter(user=request.user).order_by(order)
    context = {
        "crosswords": crosswords,
        "current_sort": sort,
    }
    return render(request, "crossword/saved_crosswords.html", context)


@login_required
def load_saved_crossword(request, pk):
    # load saved crosswords the same way new ones are loaded
    saved = get_object_or_404(SavedCrossword, pk=pk, user=request.user)

    context = {
        "crossword_grid": saved.solution_grid,
        "across_clues": saved.across_clues,
        "down_clues": saved.down_clues,
        "category": saved.category,
        "progress_grid": saved.progress_grid,
        "error_message": None,
        "from_saved": True,
        "saved_id": saved.pk,
    }
    return render(request, "crossword/crossword.html", context)


@login_required
def delete_saved_crossword(request, pk):
    cw = get_object_or_404(SavedCrossword, pk=pk, user=request.user)

    if request.method == "POST":
        cw.delete()
        return redirect("crossword:saved_crosswords")

    return redirect("crossword:saved_crosswords")
