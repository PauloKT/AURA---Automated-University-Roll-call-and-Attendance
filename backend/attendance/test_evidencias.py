"""Evidências reproduzíveis via HTTP real, com banco isolado do Django.

EVIDENCE_DIR habilita a gravação de requisições/respostas sem credenciais.
"""
import json
import os
import time
from pathlib import Path

import requests
from django.contrib.auth import get_user_model
from django.test import LiveServerTestCase, override_settings
from django.utils import timezone

from courses.models import Aula, Materia, Turma, TurmaAluno
from .models import Presenca


@override_settings(ALLOWED_HOSTS=['localhost', '127.0.0.1', 'testserver'],
                   SESSION_COOKIE_SECURE=False, CSRF_COOKIE_SECURE=False)
class EvidenciasHTTPTests(LiveServerTestCase):
    def test_cenarios_do_professor(self):
        self.records = []
        User = get_user_model()
        password = 'Teste-local-Aura-2026!'
        prof = User.objects.create_user(username='prof_evidencia', password=password,
                                       role='professor', latitude=-20.78, longitude=-51.66)
        students = [User.objects.create_user(username=name, password=password, role='aluno')
                    for name in ('aluno_a', 'aluno_b', 'sem_matricula')]
        materia = Materia.objects.create(nome='Validação AURA', codigo='EVID', carga_horaria=40, professor=prof)
        turma = Turma.objects.create(nome='Turma fictícia de testes', materia=materia, semestre='2', ano=2026)
        aula = Aula.objects.create(turma=turma, titulo='Evidências TCC', data='2026-11-12',
                                   horario_inicio='08:00', horario_fim='10:00')
        for student in students[:2]:
            TurmaAluno.objects.create(turma=turma, aluno=student)

        def login(user):
            client = requests.Session()
            self.assertEqual(client.get(self.live_server_url + '/', timeout=10).status_code, 200)
            client.headers['X-CSRFToken'] = client.cookies['csrftoken']
            response = client.post(self.live_server_url + '/api/auth/login/',
                                   json={'username': user.username, 'password': password}, timeout=10)
            self.assertEqual(response.status_code, 200, response.text)
            client.headers['X-CSRFToken'] = client.cookies['csrftoken']
            self.addCleanup(client.close)
            return client

        professor, aluno, outro, outsider = [login(user) for user in [prof, *students]]

        def sanitize(value):
            if isinstance(value, dict):
                return {key: ('[omitido]' if key in ('token', 'token_atual', 'comprovante', 'qr_image') else sanitize(item))
                        for key, item in value.items()}
            if isinstance(value, list):
                return [sanitize(item) for item in value]
            return value

        def request(title, client, method, path, payload, status, count, note=''):
            before = Presenca.objects.count()
            response = client.request(method, self.live_server_url + path, json=payload, timeout=10)
            data = response.json()
            after = Presenca.objects.count()
            self.records.append({'cenario': title, 'horario': timezone.localtime().isoformat(),
                                 'metodo': method, 'rota': path, 'entrada': sanitize(payload),
                                 'http_esperado': status, 'http_obtido': response.status_code,
                                 'resposta': sanitize(data), 'presencas_antes': before,
                                 'presencas_depois': after, 'presencas_esperadas': count,
                                 'aprovado': response.status_code == status and after == count, 'observacao': note})
            output = os.environ.get('EVIDENCE_DIR')
            if output:
                directory = Path(output)
                directory.mkdir(parents=True, exist_ok=True)
                (directory / 'http-evidencias.json').write_text(json.dumps(self.records, ensure_ascii=False, indent=2), encoding='utf-8')
            self.assertEqual(response.status_code, status, response.text)
            self.assertEqual(after, count)
            return data

        session = request('Abertura da chamada', professor, 'POST', '/api/sessoes/', {'aula': aula.pk}, 201, 0)
        sid = session['id']
        qr = request('QR válido gerado pelo servidor', professor, 'GET', f'/api/sessoes/{sid}/token/', None, 200, 0)
        self.assertTrue(qr['qr_image'].startswith('data:image/svg+xml;base64,'))
        payload = {'sessao_id': sid, 'token': qr['token_atual'], 'latitude': -20.78, 'longitude': -51.66}
        path = '/api/presenca/registrar/'
        anonymous = requests.Session()
        self.addCleanup(anonymous.close)
        request('Usuário não autenticado', anonymous, 'POST', path, payload, 401, 0)
        request('Aluno fora do raio de 100 m', aluno, 'POST', path, {**payload, 'latitude': -20.782}, 400, 0)
        first = request('QR válido e aluno dentro do raio', aluno, 'POST', path, payload, 201, 1)
        self.assertTrue(first['presenca']['valida'])
        second = request('Tentativa de presença duplicada', aluno, 'POST', path, payload, 200, 1,
                         'Operação idempotente: HTTP 200 devolve a mesma presença, sem duplicá-la.')
        self.assertEqual(first['presenca'], second['presenca'])
        request('Aluno sem matrícula', outsider, 'POST', path, payload, 400, 1)
        request('Segundo aluno matriculado fora do raio', outro, 'POST', path,
                {**payload, 'latitude': -20.782}, 400, 1)
        receipt = request('Segundo aluno prepara a confirmação', outro, 'POST',
                          f'/api/sessoes/{sid}/preparar/', {'token': qr['token_atual']}, 200, 1)
        request('Comprovante compartilhado entre usuários', aluno, 'POST', path,
                {**payload, 'comprovante': receipt['comprovante']}, 400, 1)
        request('Segundo aluno confirma com seu próprio comprovante', outro, 'POST', path,
                {'sessao_id': sid, 'comprovante': receipt['comprovante'],
                 'latitude': -20.78, 'longitude': -51.66}, 201, 2)

        # Espera real: não altera relógio nem prazo no banco.
        expires = timezone.datetime.fromisoformat(qr['token_expira_em'].replace('Z', '+00:00'))
        time.sleep(max(0, (expires - timezone.now()).total_seconds()) + 0.2)
        request('QR expirado após espera real de 30 segundos', aluno, 'POST', path, payload, 400, 2)
        request('Preparação com QR expirado', aluno, 'POST', f'/api/sessoes/{sid}/preparar/',
                {'token': qr['token_atual']}, 400, 2)
        new_qr = request('Renovação do QR expirado', professor, 'GET', f'/api/sessoes/{sid}/token/', None, 200, 2)
        self.assertNotEqual(new_qr['token_atual'], qr['token_atual'])
        request('Encerramento da chamada', professor, 'POST', f'/api/sessoes/{sid}/encerrar/', {}, 200, 2)
        request('Registro bloqueado após encerramento', aluno, 'POST', path,
                {**payload, 'token': new_qr['token_atual']}, 400, 2)
        request('Comprovante bloqueado após encerramento', outro, 'POST', path,
                {**payload, 'comprovante': receipt['comprovante']}, 400, 2)
        request('Resultado final consultado pelo professor', professor, 'GET',
                f'/api/sessoes/{sid}/resultados/', None, 200, 2)
