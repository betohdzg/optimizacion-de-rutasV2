@echo off
rem (Legado) Antes copiaba los Detallados de Drive a "historial" y reentrenaba todo cada noche.
rem Ya no copia nada: los Detallados se leen directo de Drive (Comercial\...) y solo los nuevos.
rem Se deja este archivo para que nada falle si alguna tarea vieja lo llama.
call "%~dp0auto_entrenar.bat" %*
