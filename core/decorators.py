# core/decorators.py

from functools import wraps
from django.shortcuts import redirect
from django.contrib import messages
from django.http import HttpResponseForbidden

from .models import MembroGruppo, Apiario, Gruppo, Arnia, Melario

def vede_dettagli_apiario(user, apiario):
    """
    True per il proprietario dell'apiario e per i membri del suo gruppo.
    False per chi lo vede solo perche' e' pubblico: a questi utenti non vanno
    mostrate le note (dell'apiario, delle arnie, dei controlli).
    """
    if not user.is_authenticated:
        return False
    if apiario.proprietario_id == user.id:
        return True
    return bool(apiario.gruppo_id) and MembroGruppo.objects.filter(
        utente=user, gruppo_id=apiario.gruppo_id
    ).exists()


def richiedi_appartenenza_gruppo(view_func):
    """
    Decorator che verifica che l'utente appartenga al gruppo specificato nella vista.
    La vista deve avere un parametro gruppo_id.
    """
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        gruppo_id = kwargs.get('gruppo_id')
        if not gruppo_id:
            messages.error(request, "Gruppo non specificato.")
            return redirect('gestione_gruppi')
        
        # Verifica che l'utente sia membro del gruppo
        if not Gruppo.objects.filter(id=gruppo_id, membri=request.user).exists():
            messages.error(request, "Non hai accesso a questo gruppo.")
            return redirect('gestione_gruppi')
        
        return view_func(request, *args, **kwargs)
    return _wrapped_view

def richiedi_ruolo_admin(view_func):
    """
    Decorator che verifica che l'utente sia un amministratore del gruppo.
    La vista deve avere un parametro gruppo_id.
    """
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        gruppo_id = kwargs.get('gruppo_id')
        if not gruppo_id:
            messages.error(request, "Gruppo non specificato.")
            return redirect('gestione_gruppi')
        
        # Verifica che l'utente sia un amministratore del gruppo
        try:
            membro = MembroGruppo.objects.get(utente=request.user, gruppo_id=gruppo_id)
            if membro.ruolo != 'admin':
                messages.error(request, "Non hai i permessi necessari. Solo gli amministratori possono accedere a questa funzionalità.")
                return redirect('dettaglio_gruppo', gruppo_id=gruppo_id)
        except MembroGruppo.DoesNotExist:
            messages.error(request, "Non sei membro di questo gruppo.")
            return redirect('gestione_gruppi')
        
        return view_func(request, *args, **kwargs)
    return _wrapped_view

def richiedi_permesso_scrittura(view_func):
    """
    Decorator che verifica che l'utente abbia i permessi di scrittura nel gruppo (admin o editor).
    La vista può avere un parametro gruppo_id, apiario_id, arnia_id o melario_id da cui ricavare il gruppo.
    """
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        gruppo_id = kwargs.get('gruppo_id')
        apiario_id = kwargs.get('apiario_id')
        arnia_id = kwargs.get('arnia_id')
        melario_id = kwargs.get('melario_id')  # Aggiungi questa riga
        
        # Se abbiamo arnia_id ma non apiario_id, otteniamo l'apiario dall'arnia
        if not apiario_id and not gruppo_id and arnia_id:
            try:
                arnia = Arnia.objects.get(id=arnia_id)
                apiario_id = arnia.apiario.id
            except Arnia.DoesNotExist:
                messages.error(request, "Arnia non trovata.")
                return redirect('dashboard')
        
        # Se abbiamo melario_id ma non apiario_id e non gruppo_id, otteniamo l'apiario dal melario
        if not apiario_id and not gruppo_id and melario_id:
            try:
                # Assicurati che Melario sia importato all'inizio del file
                from .models import Melario
                melario = Melario.objects.get(id=melario_id)
                arnia = melario.arnia
                apiario_id = arnia.apiario.id
            except (Melario.DoesNotExist, AttributeError):
                messages.error(request, "Melario non trovato o struttura dati non valida.")
                return redirect('dashboard')
        
        # Se abbiamo apiario_id ma non gruppo_id, otteniamo il gruppo dall'apiario
        if not gruppo_id and apiario_id:
            try:
                apiario = Apiario.objects.get(id=apiario_id)
                # Se l'utente è il proprietario dell'apiario, ha sempre accesso
                if apiario.proprietario == request.user:
                    return view_func(request, *args, **kwargs)
                # Se l'apiario è condiviso con un gruppo
                elif apiario.gruppo and apiario.condiviso_con_gruppo:
                    gruppo_id = apiario.gruppo.id
                else:
                    # L'apiario non è in un gruppo o non è condiviso
                    messages.error(request, "Non hai i permessi necessari per modificare questo apiario.")
                    return redirect('visualizza_apiario', apiario_id=apiario_id)
            except Apiario.DoesNotExist:
                messages.error(request, "Apiario non trovato.")
                return redirect('dashboard')
        
        # Se ancora non abbiamo un gruppo_id, l'utente non ha accesso
        if not gruppo_id:
            messages.error(request, "Non hai i permessi necessari per questa operazione.")
            return redirect('dashboard')
        
        # Verifica che l'utente abbia i permessi di scrittura nel gruppo
        try:
            membro = MembroGruppo.objects.get(utente=request.user, gruppo_id=gruppo_id)
            if membro.ruolo not in ['admin', 'editor']:
                messages.error(request, "Non hai i permessi necessari per questa operazione. Solo admin ed editor possono modificare le risorse.")
                return redirect('dettaglio_gruppo', gruppo_id=gruppo_id)
        except MembroGruppo.DoesNotExist:
            messages.error(request, "Non sei membro di questo gruppo.")
            if apiario_id:
                return redirect('visualizza_apiario', apiario_id=apiario_id)
            else:
                return redirect('gestione_gruppi')
        
        return view_func(request, *args, **kwargs)
    return _wrapped_view

def richiedi_proprietario_o_gruppo(view_func):
    """
    Decorator che verifica che l'utente sia il proprietario della risorsa
    o che abbia i permessi appropriati nel gruppo a cui la risorsa è condivisa.
    La vista deve avere un parametro che identifica la risorsa (es. apiario_id).
    """
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        apiario_id = kwargs.get('apiario_id')
        if not apiario_id:
            messages.error(request, "Risorsa non specificata.")
            return redirect('dashboard')
        
        try:
            apiario = Apiario.objects.get(id=apiario_id)
            
            # Se l'utente è il proprietario, ha sempre accesso
            if apiario.proprietario == request.user:
                return view_func(request, *args, **kwargs)
            
            # Se l'apiario è condiviso con un gruppo
            if apiario.gruppo and apiario.condiviso_con_gruppo:
                # Verifica che l'utente sia membro del gruppo
                try:
                    membro = MembroGruppo.objects.get(utente=request.user, gruppo=apiario.gruppo)
                    # Per gli editor e admin, consenti l'accesso completo
                    if membro.ruolo in ['admin', 'editor']:
                        return view_func(request, *args, **kwargs)
                    # Per i visualizzatori, consenti solo l'accesso in lettura
                    elif membro.ruolo == 'viewer' and request.method == 'GET':
                        return view_func(request, *args, **kwargs)
                    else:
                        messages.error(request, "Non hai i permessi necessari per questa operazione nel gruppo.")
                        return redirect('visualizza_apiario', apiario_id=apiario.id)
                except MembroGruppo.DoesNotExist:
                    pass  # Continua con i controlli di visibilità

            # Accesso in sola lettura per apiario con visibilità pubblica
            if apiario.visibilita_mappa == 'pubblico' and request.method == 'GET':
                return view_func(request, *args, **kwargs)

            # Accesso in sola lettura per apiario visibile al gruppo, se l'utente è membro
            if apiario.visibilita_mappa == 'gruppo' and apiario.gruppo and request.method == 'GET':
                if MembroGruppo.objects.filter(utente=request.user, gruppo=apiario.gruppo).exists():
                    return view_func(request, *args, **kwargs)

            messages.error(request, "Non hai accesso a questa risorsa.")
            return redirect('dashboard')
                
        except Apiario.DoesNotExist:
            messages.error(request, "Risorsa non trovata.")
            return redirect('dashboard')
    
    return _wrapped_view